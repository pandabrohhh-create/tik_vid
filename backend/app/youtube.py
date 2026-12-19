import asyncio
import html
import re
import shutil
from http.cookiejar import Cookie
from urllib.parse import parse_qs, urlsplit

from . import storage
from .network import validate_url

YOUTUBE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')


def _int(value):
    try:
        return max(0, int(float(value or 0)))
    except (ValueError, TypeError):
        return 0


def _float(value):
    try:
        return max(0.0, float(value or 0))
    except (ValueError, TypeError):
        return 0.0


def _valid_media(url):
    if not isinstance(url, str):
        return None
    url = html.unescape(url).strip()
    if url.startswith('//'):
        url = 'https:' + url
    try:
        validate_url(url, media=True)
        return url
    except ValueError:
        return None


def find_ffmpeg():
    path = shutil.which('ffmpeg')
    if path:
        return path
    # On Windows, pick up newly added Environment Variable PATH entries without requiring a reboot.
    try:
        import os
        import winreg
        for root, subkey in (
            (winreg.HKEY_CURRENT_USER, r'Environment'),
            (winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment'),
        ):
            try:
                with winreg.OpenKey(root, subkey) as key:
                    reg_path, _ = winreg.QueryValueEx(key, 'Path')
                found = shutil.which('ffmpeg', path=os.path.expandvars(reg_path))
                if found:
                    return found
            except OSError:
                continue
    except ImportError:
        pass
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def youtube_id(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or '').lower()
    if host == 'youtu.be' or host.endswith('.youtu.be'):
        match = re.match(r'^/([A-Za-z0-9_-]{11})(?:/|$)', parsed.path)
        return match.group(1) if match else None
    if not (host == 'youtube.com' or host.endswith('.youtube.com')):
        return None
    query = parse_qs(parsed.query)
    vid = query.get('v', [''])[0]
    if YOUTUBE_ID_RE.fullmatch(vid):
        return vid
    match = re.match(r'^/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{11})(?:/|$)', parsed.path)
    return match.group(1) if match else None


def _codec_name(raw):
    text = str(raw or '').lower()
    if not text or text == 'none':
        return '未知'
    if text.startswith('av01') or 'av1' in text:
        return 'AV1'
    if text.startswith(('vp9', 'vp09')):
        return 'VP9'
    if text.startswith(('avc1', 'h264')):
        return 'H.264'
    if text.startswith(('hev1', 'hvc1', 'hevc', 'h265')):
        return 'HEVC'
    if text.startswith('vp8'):
        return 'VP8'
    return text.split('.')[0].upper()


def _audio_codec_name(raw):
    text = str(raw or '').lower()
    if not text or text == 'none':
        return '未知'
    if 'opus' in text:
        return 'Opus'
    if 'mp4a' in text or 'aac' in text:
        return 'AAC'
    if 'vorbis' in text:
        return 'Vorbis'
    if 'mp3' in text:
        return 'MP3'
    if 'flac' in text:
        return 'FLAC'
    return text.split('.')[0].upper()


def _resolution_label(width, height, fps=0.0, dynamic_range=''):
    short_side = min(width, height) if (width and height) else max(width, height)
    if short_side >= 4320:
        tier = '8K' if short_side == 4320 else f'{short_side}P (8K+)'
    elif short_side >= 2160:
        tier = '4K'
    elif short_side >= 1440:
        tier = '2K'
    elif short_side >= 1080:
        tier = '1080P'
    elif short_side >= 720:
        tier = '720P'
    elif short_side > 0:
        tier = f'{short_side}P'
    else:
        tier = '视频'
    parts = [tier]
    if fps >= 48:
        parts.append(f'{round(fps)}fps')
    dr = str(dynamic_range or '').upper()
    if dr and dr != 'SDR' and any(k in dr for k in ('HDR', 'HLG', 'PQ')):
        parts.append('HDR')
    return ' '.join(parts)


def _apply_cookies(ydl, raw_cookie):
    if not raw_cookie or not raw_cookie.strip():
        return
    lines = [line.strip() for line in raw_cookie.splitlines() if line.strip()]
    netscape_applied = False
    for line in lines:
        if line.startswith('#'):
            continue
        cols = line.split('\t')
        if len(cols) >= 7:
            domain, _flag, path, secure, expires, name, value = cols[:7]
            host_only = not domain.startswith('.')
            clean_domain = domain.lower().lstrip('.')
            if not (clean_domain == 'youtube.com' or clean_domain.endswith('.youtube.com')
                    or clean_domain == 'google.com' or clean_domain.endswith('.google.com')):
                continue
            exp_int = int(expires) if expires.isdigit() and int(expires) > 0 else None
            ydl.cookiejar.set_cookie(Cookie(
                0, name, value, None, False, domain, not host_only,
                not host_only, path or '/', True, secure.upper() == 'TRUE',
                exp_int, False, None, None, {}, False,
            ))
            netscape_applied = True
    if netscape_applied:
        return
    # Standard HTTP Cookie header: key=value; key2=value2
    for entry in raw_cookie.replace('\r', ' ').replace('\n', ';').split(';'):
        key, sep, value = entry.strip().partition('=')
        if sep and key:
            ydl.cookiejar.set_cookie(Cookie(
                0, key, value, None, False, '.youtube.com', True,
                True, '/', True, True, None, True, None, None, {}, False,
            ))


def _js_runtimes():
    runtimes = {}
    deno = shutil.which('deno')
    if deno:
        runtimes['deno'] = {'path': deno}
    node = shutil.which('node')
    if node:
        runtimes['node'] = {'path': node}
    return runtimes


def normalize_youtube(info, source, final, extractor='YouTube 解析'):
    if not isinstance(info, dict):
        raise ValueError('YouTube 未返回有效作品数据')
    formats = info.get('formats') or ([info] if info.get('url') else [])

    audios = []
    for fmt in formats:
        if not isinstance(fmt, dict):
            continue
        if fmt.get('vcodec') not in (None, 'none'):
            continue
        if fmt.get('acodec') in (None, 'none'):
            continue
        if fmt.get('protocol') not in (None, 'https', 'http'):
            continue
        url = _valid_media(fmt.get('url'))
        if not url:
            continue
        ext = str(fmt.get('ext') or '').lower()
        acodec = str(fmt.get('acodec') or '').lower()
        abr = _float(fmt.get('abr') or fmt.get('tbr'))
        size = _int(fmt.get('filesize') or fmt.get('filesize_approx'))
        audios.append({
            'url': url,
            'ext': ext,
            'acodec': acodec,
            'format_id': str(fmt.get('format_id') or ''),
            'bitrate': round(abr * 1000),
            'size_bytes': size,
        })
    audios.sort(key=lambda a: (a['bitrate'], a['size_bytes']), reverse=True)
    best_m4a = next((a for a in audios if a['ext'] == 'm4a' or 'mp4a' in a['acodec']), None)
    best_opus = next((a for a in audios if a['ext'] == 'webm' or 'opus' in a['acodec']), None)
    best_audio = audios[0] if audios else None

    audio_deduped = {}
    for a in audios:
        a_codec = _audio_codec_name(a['acodec'])
        a_ext = a['ext'] if a['ext'] in ('m4a', 'webm', 'ogg', 'mp3') else ('m4a' if a_codec == 'AAC' else 'webm')
        is_drc = 'drc' in a['format_id'].lower()
        key = (a_ext, a_codec)
        cand = {
            'url': a['url'],
            'backup_urls': [],
            'width': 0,
            'height': 0,
            'bitrate': a['bitrate'],
            'size_bytes': a['size_bytes'],
            'codec': a_codec,
            'gear': a['format_id'],
            'ext': a_ext,
            'item_label': f'纯音频 ({a_ext.upper()}·直下)',
            'extract_audio': False,
            '_is_drc': is_drc,
        }
        old = audio_deduped.get(key)
        if old is None or (cand['bitrate'], not cand['_is_drc'], cand['size_bytes']) > (old['bitrate'], not old['_is_drc'], old['size_bytes']):
            audio_deduped[key] = cand
    audio_variants = []
    for item in sorted(audio_deduped.values(), key=lambda x: (x['bitrate'], x['size_bytes']), reverse=True):
        item.pop('_is_drc', None)
        audio_variants.append(item)

    deduped = {}
    for fmt in formats:
        if not isinstance(fmt, dict):
            continue
        vcodec = fmt.get('vcodec')
        if not vcodec or vcodec == 'none':
            continue
        if fmt.get('protocol') not in (None, 'https', 'http'):
            continue
        v_ext = str(fmt.get('ext') or 'mp4').lower()
        if v_ext not in ('mp4', 'webm', 'mkv', '3gp', 'mov'):
            continue
        url = _valid_media(fmt.get('url'))
        if not url:
            continue

        width = _int(fmt.get('width'))
        height = _int(fmt.get('height'))
        if not height and isinstance(fmt.get('resolution'), str):
            m = re.match(r'^(\d+)x(\d+)$', fmt['resolution'])
            if m:
                width, height = int(m.group(1)), int(m.group(2))
        fps = _float(fmt.get('fps'))
        codec = _codec_name(vcodec)
        dynamic_range = str(fmt.get('dynamic_range') or '')
        v_bitrate = round(_float(fmt.get('vbr') or fmt.get('tbr')) * 1000)
        v_size = _int(fmt.get('filesize') or fmt.get('filesize_approx'))
        is_muxed = fmt.get('acodec') not in (None, 'none')

        audio = None
        out_ext = v_ext
        if not is_muxed and best_audio:
            if v_ext == 'mp4' and best_m4a:
                audio = best_m4a
                out_ext = 'mp4'
            elif v_ext == 'webm' and best_opus:
                audio = best_opus
                out_ext = 'webm'
            else:
                audio = best_audio
                out_ext = 'mkv'

        total_size = (v_size + audio['size_bytes']) if (v_size and audio) else v_size
        total_bitrate = (v_bitrate + audio['bitrate']) if (v_bitrate and audio) else v_bitrate
        res_label = _resolution_label(width, height, fps, dynamic_range)
        item_label = f'{res_label} ({out_ext.upper()})' if not is_muxed else f'{res_label} ({out_ext.upper()}·直下)'

        fps_bucket = 60 if fps >= 48 else 30
        hdr_flag = 'HDR' if (dynamic_range and dynamic_range.upper() != 'SDR') else 'SDR'
        key = (width, height, fps_bucket, codec, hdr_flag, is_muxed)

        variant = {
            'url': url,
            'backup_urls': [],
            'width': width,
            'height': height,
            'fps': round(fps) if fps else 0,
            'bitrate': total_bitrate,
            'size_bytes': total_size,
            'codec': codec,
            'gear': str(fmt.get('format_id') or ''),
            'ext': out_ext,
            'via_playback_endpoint': False,
            'platform_original': False,
            'item_label': item_label,
            'needs_mux': bool(audio),
        }
        if audio:
            variant['audio_url'] = audio['url']
            variant['audio_ext'] = audio['ext']

        old = deduped.get(key)
        if old is None or (variant['bitrate'], variant['size_bytes']) > (old['bitrate'], old['size_bytes']):
            deduped[key] = variant

    variants = list(deduped.values())
    variants.sort(key=lambda v: (v['width'] * v['height'], v.get('fps', 0), v['bitrate'], v['size_bytes']), reverse=True)
    if not variants:
        raise ValueError('YouTube 未返回可下载的视频档位，可能需要配置 YouTube Cookie 后重试')

    cover = _valid_media(info.get('thumbnail') or '')
    if not cover:
        for thumb in reversed(info.get('thumbnails') or []):
            if isinstance(thumb, dict):
                cand = _valid_media(thumb.get('url'))
                if cand:
                    cover = cand
                    break

    top = variants[0]
    top_label = _resolution_label(top['width'], top['height'], top.get('fps', 0))
    has_ffmpeg = bool(find_ffmpeg())
    if has_ffmpeg:
        note = f'已提取全部可用画质（最高 {top_label}，保留各低分辨率档位）；高清及以上档位下载时将通过 ffmpeg 无损封装音视频，不转码。'
    else:
        note = f'已提取全部可用画质（最高 {top_label}，保留各低分辨率档位）。提示：当前未检测到 ffmpeg，720P 及以上音画分离档位需安装 ffmpeg（或 pip install imageio-ffmpeg）后才能合并下载；标有“直下”的档位可直接下载。'

    return {
        'platform': 'youtube',
        'platform_name': 'YouTube',
        'video_id': str(info.get('id') or youtube_id(final) or ''),
        'source_url': source,
        'final_url': final,
        'title': info.get('title') or '未命名 YouTube 视频',
        'author': info.get('uploader') or info.get('channel') or '未知频道',
        'cover_url': cover,
        'media_type': 'video',
        'videos': variants,
        'audios': audio_variants,
        'images': [],
        'extractor': extractor,
        'quality_note': note,
        'rendition_note': '已保留从最高画质（支持 8K/4K/2K 及以上）到低分辨率的全部档位，按分辨率、帧率与编码去重排序。',
    }


def _ytdlp_extract_youtube(canonical, cfg):
    import yt_dlp

    warnings = []

    class Quiet:
        def debug(self, message): pass
        def warning(self, message):
            warnings.append(str(message))
        def error(self, message):
            warnings.append(str(message))

    cache_dir = storage.DATA / 'yt-dlp-cache'
    cache_dir.mkdir(parents=True, exist_ok=True)
    opts = {
        'quiet': True,
        'no_warnings': False,
        'logger': Quiet(),
        'socket_timeout': 15,
        'retries': 1,
        'extractor_retries': 1,
        'noplaylist': True,
        'cachedir': str(cache_dir),
        'ignore_no_formats_error': True,
        'remote_components': ['ejs:github'],
        'http_headers': {'User-Agent': cfg['user_agent']},
    }
    runtimes = _js_runtimes()
    if runtimes:
        opts['js_runtimes'] = runtimes
    ffmpeg_path = find_ffmpeg()
    if ffmpeg_path:
        opts['ffmpeg_location'] = ffmpeg_path

    with yt_dlp.YoutubeDL(opts) as ydl:
        _apply_cookies(ydl, cfg.get('youtube_cookie', ''))
        info = ydl.extract_info(canonical, download=False)
    return info, warnings


async def parse_youtube(network, source, cfg):
    vid = youtube_id(source)
    if not vid:
        raise ValueError('未识别到 YouTube 视频 ID，请粘贴有效的 youtube.com 或 youtu.be 视频链接')
    canonical = f'https://www.youtube.com/watch?v={vid}'
    try:
        info, warnings = await asyncio.to_thread(_ytdlp_extract_youtube, canonical, cfg)
    except Exception as exc:
        msg = str(exc)
        if 'confirm' in msg.lower() and 'bot' in msg.lower():
            if cfg.get('youtube_cookie'):
                raise ValueError('YouTube 触发了人机验证，当前保存的 YouTube Cookie 可能已过期，请在设置中更新后重试') from None
            raise ValueError('YouTube 触发了人机验证（当前网络节点被限流），请在右上角设置中填写本人 YouTube Cookie 后重试') from None
        if '429' in msg:
            raise ValueError('YouTube 请求频率受限（HTTP 429），请稍后重试或在设置中填写 YouTube Cookie') from None
        if 'Private video' in msg or 'Sign in' in msg:
            raise ValueError('该 YouTube 视频需要登录或受年龄/权限限制，请在设置中填写 YouTube Cookie 后重试') from None
        raise ValueError(f'YouTube 解析失败：{msg[:160]}') from None
    try:
        return normalize_youtube(info, source, canonical)
    except ValueError:
        joined = '\n'.join(warnings).lower()
        if 'cookies are no longer valid' in joined or 'rotated' in joined:
            raise ValueError('YouTube Cookie 已失效（浏览器自动轮换了登录凭证）。建议用无痕窗口登录 YouTube 获取 Cookie 后直接关闭无痕窗口，可长期有效；或重新更新 Cookie。') from None
        if 'confirm' in joined and 'bot' in joined:
            if cfg.get('youtube_cookie'):
                raise ValueError('YouTube 触发了人机验证，当前 YouTube Cookie 可能已过期，请在设置中更新后重试') from None
            raise ValueError('YouTube 触发了人机验证（当前网络节点被限流），请在右上角设置中填写本人 YouTube Cookie 后重试') from None
        raise
