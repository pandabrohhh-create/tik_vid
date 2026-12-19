import asyncio
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import storage
from .mp4 import inspect_file
from .youtube import find_ffmpeg

MAX_BYTES = 16 * 1024 ** 3
YOUTUBE_RANGE_CHUNK = 8 * 1024 * 1024


def safe_name(value):
    value = re.sub(r'[\x00-\x1f\\/:*?"<>|]', '_', value).strip(' .')[:70] or '作品'
    if value.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(10)), *(f'LPT{i}' for i in range(10))}:
        value = '_' + value
    return value


def media_extension(head, kind):
    if len(head) >= 12 and head[4:8] == b'ftyp':
        if kind == 'image':
            if head[8:12] in (b'avif', b'avis'):
                return 'avif'
            if head[8:12] in (b'heic', b'heix', b'mif1'):
                return 'heic'
        elif kind == 'audio':
            return 'm4a'
        else:
            return 'mov' if head[8:12] == b'qt  ' else 'mp4'
    if kind in ('video', 'audio') and head.startswith(b'\x1a\x45\xdf\xa3'):
        return 'webm'
    if kind == 'audio':
        if head.startswith(b'OggS'):
            return 'ogg'
        if head.startswith(b'ID3') or (len(head) >= 2 and head[0] == 0xff and (head[1] & 0xe0) == 0xe0):
            return 'mp3'
    if kind == 'image':
        if head.startswith(b'\xff\xd8\xff'):
            return 'jpg'
        if head.startswith(b'\x89PNG\r\n\x1a\n'):
            return 'png'
        if head.startswith(b'RIFF') and head[8:12] == b'WEBP':
            return 'webp'
        if head.startswith((b'GIF87a', b'GIF89a')):
            return 'gif'
    raise ValueError('返回内容不是预期媒体，可能是平台拦截页或链接已过期，请重新解析')


class Downloads:
    def __init__(self, network):
        self.network = network
        self.jobs = {}
        self.tasks = {}
        self.slots = asyncio.Semaphore(2)

    def create(self, result, resource, kind, cfg):
        active = sum(j['state'] in ('queued', 'downloading') for j in self.jobs.values())
        if active >= 30:
            raise ValueError('队列已满，请等待下载完成')
        # Keep a bounded in-memory queue; completed downloads remain in history.
        for ident in list(self.jobs):
            if len(self.jobs) < 200:
                break
            if self.jobs[ident]['state'] not in ('queued', 'downloading'):
                self.jobs.pop(ident)
        ident = uuid.uuid4().hex
        job = {'id': ident, 'title': result['title'], 'state': 'queued', 'received': 0,
               'total': 0, 'speed': 0, 'error': '', 'filename': '', 'source_url': result['source_url'],
               'created_at': datetime.now(timezone.utc).isoformat(),
               'quality': resource.get('label', {'video': '视频', 'audio': '纯音频', 'image': '图片'}.get(kind, '媒体'))}
        self.jobs[ident] = job
        self.tasks[ident] = asyncio.create_task(self._run(job, resource, kind, cfg))
        self.tasks[ident].add_done_callback(lambda _: self.tasks.pop(ident, None))
        return job

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def cancel(self, ident):
        task = self.tasks.get(ident)
        if task:
            self.jobs[ident]['state'] = 'cancelled'
            task.cancel()

    async def _run(self, job, resource, kind, cfg):
        temp_files = []
        try:
            async with self.slots:
                job['state'] = 'downloading'
                directory = storage.inside_root(cfg['download_dir'])
                directory.mkdir(parents=True, exist_ok=True)
                audio_url = resource.get('audio_url') if kind == 'video' else None
                extract_audio = bool(resource.get('extract_audio')) if kind == 'audio' else False
                if audio_url:
                    ffmpeg_path = find_ffmpeg()
                    if not ffmpeg_path:
                        raise ValueError('合并 YouTube 高清视频与音频需要 ffmpeg；请安装 ffmpeg 或运行 pip install imageio-ffmpeg 后重试（带“直下”标识的档位可直接下载）')
                    video_part = directory / (job['id'] + '.v.part')
                    audio_part = directory / (job['id'] + '.a.part')
                    out_ext = resource.get('ext') or 'mp4'
                    mux_part = directory / (job['id'] + '.mux.' + out_ext)
                    temp_files.extend([video_part, audio_part, mux_part])
                    await self._transfer(resource['url'], cfg, video_part, job, 'video')
                    video_bytes = video_part.stat().st_size
                    await self._transfer(audio_url, cfg, audio_part, job, 'audio', base_received=video_bytes)
                    await self._mux_media(ffmpeg_path, video_part, audio_part, mux_part, out_ext)
                    temporary = mux_part
                    extension = out_ext
                elif extract_audio:
                    ffmpeg_path = find_ffmpeg()
                    if not ffmpeg_path:
                        raise ValueError('从视频提取纯音频需要 ffmpeg；请安装 ffmpeg 或运行 pip install imageio-ffmpeg 后重试')
                    video_part = directory / (job['id'] + '.v.part')
                    temp_files.append(video_part)
                    candidates = [resource['url'], *resource.get('backup_urls', [])]
                    for index, url in enumerate(candidates[:3]):
                        try:
                            src_ext = await self._transfer(url, cfg, video_part, job, 'video')
                            break
                        except (httpx.HTTPError, ValueError, OSError):
                            if index == min(len(candidates), 3) - 1:
                                raise
                    temporary, extension = await self._extract_audio(
                        ffmpeg_path, video_part, directory, job['id'], src_ext, temp_files
                    )
                else:
                    temporary = directory / (job['id'] + '.part')
                    temp_files.append(temporary)
                    candidates = [resource['url'], *resource.get('backup_urls', [])]
                    for index, url in enumerate(candidates[:3]):
                        try:
                            extension = await self._transfer(url, cfg, temporary, job, kind)
                            break
                        except (httpx.HTTPError, ValueError, OSError):
                            if index == min(len(candidates), 3) - 1:
                                raise
                filename = f"{safe_name(job['title'])}_{job['id'][:10]}.{extension}"
                destination = directory / filename
                # UUID names plus exclusive reservation protect against concurrent overwrites.
                with destination.open('xb'):
                    pass
                try:
                    temporary.replace(destination)
                except BaseException:
                    destination.unlink(missing_ok=True)
                    raise
                job.update(filename=str(destination.relative_to(storage.ROOT)), received=destination.stat().st_size,
                           total=destination.stat().st_size, speed=0)
                if kind == 'video':
                    verified = inspect_file(destination)
                    if not verified and resource.get('width') and resource.get('height'):
                        verified = {'width': resource['width'], 'height': resource['height']}
                    if verified:
                        job['verified_media'] = verified
                elif kind == 'audio' and extension == 'm4a':
                    verified = inspect_file(destination)
                    if verified and verified.get('duration_seconds'):
                        job['verified_media'] = verified
                storage.record({**job, 'state': 'completed'})
                job['state'] = 'completed'
        except asyncio.CancelledError:
            job.update(state='cancelled', speed=0)
            raise
        except Exception as error:
            if isinstance(error, httpx.HTTPError):
                message = '媒体请求失败或链接已过期，请重新解析后重试'
            elif isinstance(error, OSError):
                message = '文件保存失败，请检查目录权限和磁盘空间'
            else:
                message = str(error)
            job.update(state='failed', error=message, speed=0)
        finally:
            for path in temp_files:
                path.unlink(missing_ok=True)

    async def _mux_media(self, ffmpeg_path, video_part, audio_part, output_part, out_ext):
        args = [
            ffmpeg_path, '-y', '-loglevel', 'error',
            '-i', str(video_part), '-i', str(audio_part),
            '-c', 'copy', '-map', '0:v:0', '-map', '1:a:0',
        ]
        if out_ext == 'mp4':
            args.extend(['-movflags', '+faststart'])
        args.append(str(output_part))
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await proc.communicate()
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
        if proc.returncode != 0 or not output_part.is_file() or output_part.stat().st_size == 0:
            err = (stderr or b'').decode('utf-8', errors='replace').strip()
            raise ValueError('音视频无损封装失败：' + (err[:160] if err else 'ffmpeg 返回异常'))

    async def _run_ffmpeg(self, args):
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await proc.communicate()
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
        return proc.returncode, (stderr or b'').decode('utf-8', errors='replace').strip()

    async def _extract_audio(self, ffmpeg_path, video_part, directory, job_id, src_ext, temp_files):
        out_ext = 'webm' if src_ext == 'webm' else 'm4a'
        out_part = directory / (job_id + '.audio.' + out_ext)
        temp_files.append(out_part)
        args = [
            ffmpeg_path, '-y', '-loglevel', 'error',
            '-i', str(video_part),
            '-vn', '-map', '0:a:0', '-c:a', 'copy',
        ]
        if out_ext == 'm4a':
            args.extend(['-movflags', '+faststart'])
        args.append(str(out_part))
        code, err = await self._run_ffmpeg(args)
        if code == 0 and out_part.is_file() and out_part.stat().st_size > 0:
            return out_part, out_ext
        lowered = err.lower()
        if 'matches no streams' in lowered or 'does not contain any stream' in lowered:
            raise ValueError('该视频不包含音轨，无法提取纯音频')
        # Fallback to AAC M4A only if the source audio codec cannot be stream-copied into the container.
        fallback_part = directory / (job_id + '.audio_aac.m4a')
        temp_files.append(fallback_part)
        fb_args = [
            ffmpeg_path, '-y', '-loglevel', 'error',
            '-i', str(video_part),
            '-vn', '-map', '0:a:0', '-c:a', 'aac', '-b:a', '192k',
            '-movflags', '+faststart', str(fallback_part),
        ]
        fb_code, fb_err = await self._run_ffmpeg(fb_args)
        if fb_code == 0 and fallback_part.is_file() and fallback_part.stat().st_size > 0:
            return fallback_part, 'm4a'
        detail = fb_err or err
        raise ValueError('纯音频提取失败：' + (detail[:160] if detail else 'ffmpeg 返回异常'))

    async def _transfer(self, url, cfg, temporary, job, kind, base_received=0):
        host = (urlsplit(url).hostname or '').lower()
        if host == 'googlevideo.com' or host.endswith('.googlevideo.com'):
            return await self._transfer_ranged(url, cfg, temporary, job, kind, base_received=base_received)
        response = await self.network.open(url, cfg, media=True)
        try:
            size = response.headers.get('content-length', '')
            total = int(size) if size.isdigit() else 0
            if base_received + total > MAX_BYTES:
                raise ValueError('单个媒体超过 16 GB 限制')
            if response.status_code != 200:
                raise ValueError('服务器没有返回完整媒体文件，请重新解析')
            job.update(total=(base_received + total) if total else 0, received=base_received, speed=0)
            start = time.monotonic()
            head = bytearray()
            received_here = 0
            # File writes are dispatched off the event loop; memory is bounded by chunk size.
            with temporary.open('wb') as output:
                async for chunk in response.aiter_bytes(chunk_size=256 * 1024):
                    if not chunk:
                        continue
                    if len(head) < 32:
                        head.extend(chunk[:32 - len(head)])
                        if len(head) >= 16:
                            media_extension(head, kind)
                    if base_received + received_here + len(chunk) > MAX_BYTES:
                        raise ValueError('单个媒体超过 16 GB 限制')
                    write_task = asyncio.create_task(asyncio.to_thread(output.write, chunk))
                    try:
                        await asyncio.shield(write_task)
                    except asyncio.CancelledError:
                        # Wait for the outstanding file write before closing/unlinking
                        # the handle, especially important on Windows.
                        await write_task
                        raise
                    received_here += len(chunk)
                    job['received'] = base_received + received_here
                    job['speed'] = round(received_here / max(0.01, time.monotonic() - start))
            if total and received_here != total:
                raise ValueError('媒体传输不完整，请重试')
            return media_extension(head, kind)
        finally:
            await response.aclose()

    async def _transfer_ranged(self, url, cfg, temporary, job, kind, base_received=0):
        # YouTube googlevideo.com throttles single un-ranged GETs; fetching in 8 MiB
        # Range chunks avoids throttling while keeping streaming memory bounded.
        start = time.monotonic()
        head = bytearray()
        received_here = 0
        total = None
        pos = 0
        with temporary.open('wb') as output:
            while total is None or pos < total:
                end = (min(pos + YOUTUBE_RANGE_CHUNK, total) - 1) if total is not None else (pos + YOUTUBE_RANGE_CHUNK - 1)
                response = await self.network.open(url, cfg, media=True, byte_range=(pos, end))
                try:
                    if response.status_code == 206:
                        match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('content-range', ''))
                        if not match:
                            raise ValueError('服务器返回了无效的分片范围，请重新解析')
                        r_start, r_end, r_total = map(int, match.groups())
                        if r_start != pos:
                            raise ValueError('媒体分片偏移不一致，请重试')
                        if total is None:
                            total = r_total
                            if base_received + total > MAX_BYTES:
                                raise ValueError('单个媒体超过 16 GB 限制')
                            job.update(total=base_received + total, received=base_received, speed=0)
                        expected_chunk = r_end - r_start + 1
                    elif response.status_code == 200 and pos == 0:
                        size = response.headers.get('content-length', '')
                        total = int(size) if size.isdigit() else 0
                        if base_received + total > MAX_BYTES:
                            raise ValueError('单个媒体超过 16 GB 限制')
                        job.update(total=(base_received + total) if total else 0, received=base_received, speed=0)
                        expected_chunk = total
                    else:
                        raise ValueError('服务器没有返回完整媒体文件，请重新解析')
                    chunk_got = 0
                    async for chunk in response.aiter_bytes(chunk_size=256 * 1024):
                        if not chunk:
                            continue
                        if len(head) < 32:
                            head.extend(chunk[:32 - len(head)])
                            if len(head) >= 16:
                                media_extension(head, kind)
                        if base_received + received_here + len(chunk) > MAX_BYTES:
                            raise ValueError('单个媒体超过 16 GB 限制')
                        write_task = asyncio.create_task(asyncio.to_thread(output.write, chunk))
                        try:
                            await asyncio.shield(write_task)
                        except asyncio.CancelledError:
                            await write_task
                            raise
                        chunk_got += len(chunk)
                        received_here += len(chunk)
                        job['received'] = base_received + received_here
                        job['speed'] = round(received_here / max(0.01, time.monotonic() - start))
                    if expected_chunk and chunk_got != expected_chunk:
                        raise ValueError('媒体分片传输不完整，请重试')
                    pos += chunk_got
                    if response.status_code == 200:
                        break
                    if chunk_got == 0:
                        break
                finally:
                    await response.aclose()
        if total and received_here != total:
            raise ValueError('媒体传输不完整，请重试')
        return media_extension(head, kind)
