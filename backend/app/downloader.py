import asyncio
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

from . import storage
from .mp4 import inspect_file

MAX_BYTES = 4 * 1024 ** 3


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
        else:
            return 'mov' if head[8:12] == b'qt  ' else 'mp4'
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
               'created_at': datetime.now(timezone.utc).isoformat(), 'quality': resource.get('label', '视频' if kind == 'video' else '图片')}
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
        temporary = None
        try:
            async with self.slots:
                job['state'] = 'downloading'
                directory = storage.inside_root(cfg['download_dir'])
                directory.mkdir(parents=True, exist_ok=True)
                temporary = directory / (job['id'] + '.part')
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
                    job['verified_media'] = inspect_file(destination)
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
            if temporary:
                temporary.unlink(missing_ok=True)

    async def _transfer(self, url, cfg, temporary, job, kind):
        response = await self.network.open(url, cfg, media=True)
        try:
            size = response.headers.get('content-length', '')
            total = int(size) if size.isdigit() else 0
            if total > MAX_BYTES:
                raise ValueError('单个媒体超过 4 GB 限制')
            if response.status_code != 200:
                raise ValueError('服务器没有返回完整媒体文件，请重新解析')
            job.update(total=total, received=0, speed=0)
            start = time.monotonic()
            head = bytearray()
            # File writes are dispatched off the event loop; memory is bounded by chunk size.
            with temporary.open('wb') as output:
                async for chunk in response.aiter_bytes(chunk_size=256 * 1024):
                    if not chunk:
                        continue
                    if len(head) < 32:
                        head.extend(chunk[:32 - len(head)])
                        if len(head) >= 16:
                            media_extension(head, kind)
                    if job['received'] + len(chunk) > MAX_BYTES:
                        raise ValueError('单个媒体超过 4 GB 限制')
                    write_task = asyncio.create_task(asyncio.to_thread(output.write, chunk))
                    try:
                        await asyncio.shield(write_task)
                    except asyncio.CancelledError:
                        # Wait for the outstanding file write before closing/unlinking
                        # the handle, especially important on Windows.
                        await write_task
                        raise
                    job['received'] += len(chunk)
                    job['speed'] = round(job['received'] / max(0.01, time.monotonic() - start))
            if total and job['received'] != total:
                raise ValueError('媒体传输不完整，请重试')
            return media_extension(head, kind)
        finally:
            await response.aclose()
