import asyncio
import copy
import hashlib
import html
import json
import re
import time
from collections import OrderedDict
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit, urlencode

from .instagram import instagram_shortcode, parse_instagram
from .mp4 import inspect_bytes, inspect_ranges
from .network import detect_platform, validate_url
from .weibo import parse_weibo, weibo_id
from .youtube import parse_youtube, youtube_id

SHARE_USER_AGENT = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
    'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1')


def extract_url(text):
    for match in re.finditer(r'https?://[^\s<>"\'，。；！）】]+', text):
        url = match.group().rstrip('.,!?;:)\u300b\u300d')
        try:
            validate_url(url)
            return url
        except ValueError:
            continue
    raise ValueError('请粘贴抖音、微博、Instagram 或 YouTube 作品链接')


def video_id(url):
    match = re.search(r'/(?:video|note|share/video|share/slides)/(\d{10,25})(?:/|$|\?)', url)
    if match:
        return match[1]
    query = parse_qs(urlsplit(url).query)
    for key in ('modal_id', 'aweme_id', 'item_ids'):
        value = query.get(key, [''])[0]
        if re.fullmatch(r'\d{10,25}', value):
            return value
    return None


def urls(address, playback=False):
    if isinstance(address, str):
        candidates = [address]
    elif isinstance(address, list):
        candidates = address
    elif isinstance(address, dict):
        candidates = address.get('url_list', address.get('urlList', []))
    else:
        candidates = []
    result = []
    for value in candidates:
        if not isinstance(value, str):
            continue
        value = html.unescape(value)
        if value.startswith('//'):
            value = 'https:' + value
        parsed = urlsplit(value)
        if playback and parsed.path == '/aweme/v1/playwm/' and parsed.hostname in ('aweme.snssdk.com', 'www.iesdouyin.com'):
            query = parse_qs(parsed.query)
            vid_param = (query.get('video_id') or [''])[0]
            if vid_param:
                if _audio_ext_from_url(vid_param):
                    value = vid_param
                else:
                    # The mobile share page points to a watermarked 720p redirect.
                    # Request the normal playback endpoint, preserving its media ID.
                    query.pop('logo_name', None)
                    # "1080p" can be a misleading server-side preset: in the supplied
                    # real test it returned 576x1024 while original returned 720x1280.
                    # The query name alone is never exposed as proof of original quality.
                    query['ratio'] = ['original']
                    value = urlunsplit(('https', parsed.netloc, '/aweme/v1/play/', urlencode(query, doseq=True), ''))
        try:
            validate_url(value, media=True)
            # Do not claim watermarked download_addr resources as clean playback.
            if '/playwm/' not in value:
                result.append(value)
        except ValueError:
            pass
    return list(dict.fromkeys(result))


def integer(value):
    try:
        return max(0, int(value or 0))
    except (ValueError, TypeError):
        return 0


def find_item(root, wanted):
    queue = [root]
    fallback = None
    while queue:
        value = queue.pop()
        if isinstance(value, dict):
            if ('video' in value or 'images' in value) and ('aweme_id' in value or 'awemeId' in value):
                ident = str(value.get('aweme_id', value.get('awemeId')))
                if wanted and ident == wanted:
                    return value
                if not wanted:
                    fallback = value
            queue.extend(value.values())
        elif isinstance(value, list):
            queue.extend(value)
    return fallback


def hydration(page, wanted):
    # Decode JSON only. No execution of page JavaScript and no .mp4 scraping.
    scripts = re.findall(r'<script\b[^>]*>(.*?)</script\s*>', page, re.S | re.I)
    decoder = json.JSONDecoder()
    for script in scripts:
        candidates = [script.strip(), unquote(html.unescape(script.strip()))]
        for marker in ('_ROUTER_DATA', '__INITIAL_STATE__', '__NEXT_DATA__'):
            found = re.search(r'(?:window\.)?' + marker + r'\s*=\s*', script)
            if found:
                candidates.append(script[found.end():].lstrip())
        for candidate in candidates:
            try:
                data, _ = decoder.raw_decode(candidate)
            except (ValueError, TypeError):
                continue
            item = find_item(data, wanted)
            if item:
                return item
    return None


AUDIO_URL_EXTS = {'.mp3': 'mp3', '.m4a': 'm4a', '.aac': 'm4a', '.ogg': 'ogg', '.opus': 'ogg', '.webm': 'webm'}


def _audio_ext_from_url(url):
    path = urlsplit(url).path.lower()
    for suffix, ext in AUDIO_URL_EXTS.items():
        if path.endswith(suffix):
            return ext
    return None


def normalize(item, source, final):
    video = item.get('video') or {}
    variants = []
    seen = set()
    audios = []
    seen_audio = set()

    def add_audio(address, label='原生配乐'):
        candidates = urls(address)
        if not candidates or candidates[0] in seen_audio:
            return
        ext = _audio_ext_from_url(candidates[0])
        if not ext:
            return
        seen_audio.add(candidates[0])
        codec = {'mp3': 'MP3', 'm4a': 'AAC', 'ogg': 'OGG', 'webm': 'Opus'}.get(ext, ext.upper())
        addr = address if isinstance(address, dict) else {}
        audios.append({
            'url': candidates[0],
            'backup_urls': candidates[1:],
            'width': 0,
            'height': 0,
            'bitrate': 0,
            'size_bytes': integer(addr.get('data_size')),
            'codec': codec,
            'gear': 'native_audio',
            'ext': ext,
            'item_label': f'{label} ({ext.upper()}·直下)',
            'extract_audio': False,
            'multi_clip': False,
        })

    def add(address, bitrate=0, gear='', codec='', item_label=''):
        candidates = urls(address, playback=True)
        if not candidates or candidates[0] in seen:
            return
        if _audio_ext_from_url(candidates[0]):
            add_audio(address, label='原生配乐')
            return
        seen.add(candidates[0])
        addr = address if isinstance(address, dict) else {}
        # A rendition with missing dimensions must not inherit the top-level best dimensions.
        width = integer(addr.get('width'))
        height = integer(addr.get('height'))
        redirected = '/aweme/v1/play/' in candidates[0]
        # A redirect endpoint may return a lower rendition. Dimensions in the share
        # page describe the work, not proof of the returned file's resolution.
        if redirected:
            width = height = 0
        variant = {'url': candidates[0], 'backup_urls': candidates[1:], 'width': width,
            'height': height, 'bitrate': integer(bitrate), 'size_bytes': integer(addr.get('data_size')),
            'codec': codec or '未知', 'gear': str(gear), 'ext': 'mp4',
            'via_playback_endpoint': redirected,
            'platform_original': 'original' in str(gear).lower() or 'origin' == str(gear).lower()}
        if item_label:
            variant['item_label'] = item_label
        variants.append(variant)

    for rate in video.get('bit_rate', video.get('bitRate', [])) or []:
        for key, codec in (('play_addr', ''), ('play_addr_265', 'HEVC'), ('play_addr_h264', 'H.264'),
                           ('play_addr_bytevc1', 'HEVC')):
            add(rate.get(key), rate.get('bit_rate', rate.get('bitRate')), rate.get('gear_name', ''),
                codec or ('HEVC' if rate.get('is_bytevc1') or rate.get('is_h265') else 'H.264'))
    for key, codec in (('play_addr', ''), ('playAddr', ''), ('play_addr_h264', 'H.264'),
                       ('play_addr_265', 'HEVC'), ('play_addr_bytevc1', 'HEVC'), ('play_addr_origin', '')):
        address = video.get(key)
        if address and isinstance(address, dict):
            address = dict(address)
            address.setdefault('width', video.get('width'))
            address.setdefault('height', video.get('height'))
        add(address, gear='original' if key == 'play_addr_origin' else '', codec=codec)
    # The public source rendition is selected by "default", not "original".
    # Use only a platform-provided media ID; never guess storage object URLs or
    # forward download_addr's watermarked URLs as clean video.
    for key in ('download_addr', 'play_addr', 'playAddr'):
        address = video.get(key) or {}
        uri = address.get('uri') if isinstance(address, dict) else None
        if isinstance(uri, str) and re.fullmatch(r'[A-Za-z0-9_-]{10,160}', uri):
            for ratio, gear in (('default', 'source_candidate'), ('original', 'playback_candidate'),
                                ('1080p', '1080_candidate')):
                add({'url_list': ['https://aweme.snssdk.com/aweme/v1/play/?' +
                    urlencode({'video_id': uri, 'ratio': ratio, 'line': '0'})]}, gear=gear)
            break
    images = []
    live_idx = 0
    for image in item.get('images') or []:
        preview_candidates = urls(image.get('display_image', {})) or urls(image.get('thumbnail', {}))
        candidates = (urls(image.get('download_url_list', [])) or urls(image.get('origin_image', {}))
                     or urls(image.get('origin_image_url', {})) or urls(image))
        if candidates:
            images.append({'url': candidates[0], 'backup_urls': candidates[1:],
                           'preview_url': preview_candidates[0] if preview_candidates else candidates[0], 'ext': 'jpg',
                           'width': integer(image.get('width')), 'height': integer(image.get('height'))})
        live_vid = image.get('video')
        if isinstance(live_vid, dict):
            live_candidates = []
            for rate in live_vid.get('bit_rate') or []:
                for key, codec in (('play_addr', ''), ('play_addr_265', 'HEVC'), ('play_addr_h264', 'H.264')):
                    addr = rate.get(key)
                    cands = [u for u in urls(addr) if not _audio_ext_from_url(u)]
                    if cands and isinstance(addr, dict):
                        live_candidates.append((
                            integer(addr.get('width') or live_vid.get('width')),
                            integer(addr.get('height') or live_vid.get('height')),
                            integer(rate.get('bit_rate')),
                            integer(addr.get('data_size')),
                            cands,
                            codec or ('HEVC' if rate.get('is_bytevc1') or rate.get('is_h265') else 'H.264'),
                        ))
            for key, codec in (('play_addr', ''), ('play_addr_h264', 'H.264'), ('play_addr_265', 'HEVC')):
                addr = live_vid.get(key)
                cands = [u for u in urls(addr) if not _audio_ext_from_url(u)]
                if cands and isinstance(addr, dict):
                    live_candidates.append((
                        integer(addr.get('width') or live_vid.get('width')),
                        integer(addr.get('height') or live_vid.get('height')),
                        0,
                        integer(addr.get('data_size')),
                        cands,
                        codec or 'H.264',
                    ))
            if live_candidates:
                live_candidates.sort(key=lambda x: (x[0] * x[1], x[2], x[3]), reverse=True)
                w, h, br, sz, cands, codec = live_candidates[0]
                if cands[0] not in seen:
                    live_idx += 1
                    seen.add(cands[0])
                    variants.append({
                        'url': cands[0], 'backup_urls': cands[1:],
                        'width': w, 'height': h, 'bitrate': br, 'size_bytes': sz,
                        'codec': codec, 'gear': 'livephoto', 'ext': 'mp4',
                        'via_playback_endpoint': False, 'platform_original': False,
                        'item_label': f'实况视频 {live_idx}',
                    })
    variants.sort(key=lambda v: (v['width'] * v['height'], v['bitrate'], v['size_bytes']), reverse=True)
    if images:
        music = item.get('music') or {}
        if isinstance(music, dict) and music.get('play_url'):
            add_audio(music['play_url'], label='原生配乐')
    author = item.get('author') or {}
    cover = urls(video.get('origin_cover')) or urls(video.get('cover'))
    if not cover and images:
        cover = [images[0]['preview_url']]
    if not variants and not images and not audios:
        raise ValueError('作品数据中没有可下载的播放资源，可能需要更新 Cookie 或解析器')
    media_type = 'mixed' if (variants and images) else ('images' if images else 'video')
    return {'platform': 'douyin', 'platform_name': '抖音',
            'video_id': str(item.get('aweme_id', item.get('awemeId', video_id(final) or ''))),
            'source_url': source, 'final_url': final, 'title': item.get('desc') or '未命名作品',
            'author': author.get('nickname') or '未知作者', 'cover_url': cover[0] if cover else None,
            'media_type': media_type, 'videos': variants, 'audios': audios, 'images': images,
            'quality_note': '最佳可用为当前接口返回的最高规格；不等同于作者上传源文件。资源直接保存，不转码。'}


def ytdlp_extract(canonical, cfg):
    import yt_dlp

    class Quiet:
        def debug(self, message): pass
        def warning(self, message): pass
        def error(self, message): pass

    # Cookies are scoped in memory. Never put a login cookie in global http_headers.
    with yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True, 'logger': Quiet(),
            'socket_timeout': 12, 'retries': 0, 'extractor_retries': 0,
            'noplaylist': True, 'proxy': '', 'cachedir': False,
            'http_headers': {'User-Agent': cfg['user_agent']}}) as ydl:
        if cfg.get('cookie'):
            from http.cookiejar import Cookie
            for entry in cfg['cookie'].split(';'):
                key, sep, value = entry.strip().partition('=')
                if sep and key:
                    ydl.cookiejar.set_cookie(Cookie(0, key, value, None, False, '.douyin.com', True,
                        True, '/', True, True, None, True, None, None, {}, False))
        info = ydl.extract_info(canonical, download=False)
    variants = []
    for fmt in info.get('formats') or [info]:
        candidates = urls(fmt.get('url', ''))
        if (not candidates or fmt.get('vcodec') == 'none' or fmt.get('acodec') == 'none'
                or fmt.get('ext') != 'mp4' or fmt.get('protocol') not in (None, 'https', 'http')):
            continue
        variants.append({'url': candidates[0], 'backup_urls': [], 'ext': 'mp4',
            'width': integer(fmt.get('width')), 'height': integer(fmt.get('height')),
            'bitrate': integer((fmt.get('tbr') or 0) * 1000),
            'size_bytes': integer(fmt.get('filesize') or fmt.get('filesize_approx')),
            'codec': fmt.get('vcodec') or '未知', 'gear': fmt.get('format_id', ''), 'platform_original': False})
    variants.sort(key=lambda v: (v['width'] * v['height'], v['bitrate'], v['size_bytes']), reverse=True)
    if not variants:
        raise ValueError('备用解析器没有返回可直接保存的音视频资源')
    return {'platform': 'douyin', 'platform_name': '抖音',
        'source_url': canonical, 'final_url': canonical, 'video_id': str(info.get('id', '')),
        'title': info.get('title') or '未命名作品', 'author': info.get('uploader') or '未知作者',
        'cover_url': (urls(info.get('thumbnail', '')) or [None])[0], 'media_type': 'video',
        'videos': variants, 'images': [],
        'quality_note': '最佳可用为当前接口返回的最高规格；不等同于作者上传源文件。资源直接保存，不转码。'}


def ensure_audio_options(result):
    if not isinstance(result, dict):
        return result
    existing = result.get('audios')
    if isinstance(existing, list) and existing:
        return result
    videos = result.get('videos') or []
    if not videos:
        result['audios'] = []
        return result

    audios = []
    clip_groups = OrderedDict()
    for v in videos:
        label = str(v.get('item_label') or '')
        match = re.match(r'^((?:实况视频|轮播视频|视频)\s*\d+)', label)
        if v.get('gear') == 'livephoto' or match:
            clip_key = match.group(1) if match else label or v['url']
            if clip_key not in clip_groups:
                clip_groups[clip_key] = v

    if clip_groups:
        for clip_key, src in clip_groups.items():
            ext = 'webm' if src.get('ext') == 'webm' else 'm4a'
            if clip_key.startswith('实况视频'):
                audio_label = clip_key.replace('实况视频', '实况音频', 1) + f' ({ext.upper()}·提取)'
            elif clip_key.startswith('轮播视频'):
                audio_label = clip_key.replace('轮播视频', '轮播音频', 1) + f' ({ext.upper()}·提取)'
            else:
                audio_label = f'{clip_key} 纯音频 ({ext.upper()}·提取)'
            audios.append({
                'url': src['url'],
                'backup_urls': list(src.get('backup_urls') or []),
                'width': 0,
                'height': 0,
                'bitrate': 0,
                'size_bytes': 0,
                'duration_seconds': src.get('duration_seconds', 0),
                'codec': '原音轨',
                'gear': 'audio_extract',
                'ext': ext,
                'item_label': audio_label,
                'extract_audio': True,
                'multi_clip': True,
            })
    else:
        best = videos[0]
        ext = 'webm' if best.get('ext') == 'webm' else 'm4a'
        audios.append({
            'url': best['url'],
            'backup_urls': list(best.get('backup_urls') or []),
            'width': 0,
            'height': 0,
            'bitrate': 0,
            'size_bytes': 0,
            'duration_seconds': best.get('duration_seconds', 0),
            'codec': '原音轨',
            'gear': 'audio_extract',
            'ext': ext,
            'item_label': f'纯音频 ({ext.upper()}·提取)',
            'extract_audio': True,
            'multi_clip': False,
        })
    result['audios'] = audios
    return result


class Parser:
    def __init__(self, network):
        self.network = network
        self.cache = OrderedDict()
        self.pending = {}
        self.slots = asyncio.Semaphore(2)
        self.probe_slots = asyncio.Semaphore(3)

    def clear(self):
        self.cache.clear()

    async def parse(self, text, cfg, refresh=False):
        source = extract_url(text)
        platform = detect_platform(source)
        if platform == 'weibo':
            cache_target = ('weibo', weibo_id(source) or source)
        elif platform == 'instagram':
            cache_target = ('instagram', instagram_shortcode(source) or source)
        elif platform == 'youtube':
            cache_target = ('youtube', youtube_id(source) or source)
        else:
            cache_target = video_id(source) or source
        auth_fingerprint = '\0'.join((
            cfg.get('cookie', ''),
            cfg.get('weibo_cookie', ''),
            cfg.get('instagram_cookie', ''),
            cfg.get('youtube_cookie', ''),
            cfg['user_agent'],
        ))
        key = (cache_target, hashlib.sha256(auth_fingerprint.encode()).hexdigest())
        if not refresh and key in self.cache:
            timestamp, result = self.cache[key]
            if time.monotonic() - timestamp < cfg.get('cache_seconds', 120):
                return copy.deepcopy(result), True
        if key in self.pending:
            return copy.deepcopy(await asyncio.shield(self.pending[key])), True
        task = asyncio.create_task(self._run(source, cfg))
        self.pending[key] = task
        # A disconnected HTTP caller must not cancel work shared with other callers.
        def finished(done):
            self.pending.pop(key, None)
            if not done.cancelled() and done.exception() is None:
                self.cache[key] = (time.monotonic(), done.result())
                while len(self.cache) > 128:
                    self.cache.popitem(last=False)
        task.add_done_callback(finished)
        return copy.deepcopy(await asyncio.shield(task)), False

    async def _run(self, source, cfg):
        async with self.slots:
            result = await self._run_platform(source, cfg)
            return ensure_audio_options(result)

    async def _run_platform(self, source, cfg):
            platform = detect_platform(source)
            if platform == 'weibo':
                return await parse_weibo(self.network, source, cfg)
            if platform == 'instagram':
                return await parse_instagram(self.network, source, cfg)
            if platform == 'youtube':
                return await parse_youtube(self.network, source, cfg)
            # The share site serves usable hydration data to mobile clients; desktop
            # requests can receive a verification page instead of the same payload.
            share_cfg = cfg | {'user_agent': SHARE_USER_AGENT}
            wanted = video_id(source)
            if not wanted:
                resolved = await self.network.resolve_share(source, share_cfg, video_id)
                wanted = video_id(resolved)
                if not wanted:
                    raise ValueError('分享链接未跳转到单个作品，可能已失效或被平台拦截')
            if cfg.get('cookie'):
                # A logged-in detail response can expose richer rendition lists
                # than the public mobile share page. Prefer it when available.
                try:
                    detail_url = f'https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id={wanted}'
                    _, detail_text = await self.network.page(detail_url, cfg)
                    detailed_item = find_item(json.loads(detail_text), wanted)
                    if detailed_item:
                        detailed = normalize(detailed_item, source, f'https://www.douyin.com/video/{wanted}')
                        await self._probe_best(detailed, cfg)
                        detailed['extractor'] = '登录态作品详情'
                        return detailed
                except (ValueError, OSError):
                    pass
                except Exception:
                    pass
            # Known IDs skip the tracking share redirect entirely.
            target = f'https://www.iesdouyin.com/share/video/{wanted}/' if wanted else source
            final, page = await self.network.page(target, share_cfg)
            wanted = wanted or video_id(final)
            item = hydration(page, wanted)
            if not item:
                # The first anonymous share request can establish a server session.
                # Retry only once, reusing that session; no JS/CAPTCHA execution.
                await asyncio.sleep(.25)
                final, page = await self.network.page(target, share_cfg)
                item = hydration(page, wanted)
            from_feed = False
            if not item:
                try:
                    item = await self._feed_item(wanted, cfg)
                    from_feed = bool(item)
                except Exception:
                    pass
            if item:
                result = normalize(item, source, final)
                result['_feed_item'] = item if from_feed else None
                await self._probe_best(result, cfg)
                result.pop('_feed_item', None)
                result['extractor'] = '移动作品详情' if from_feed else '作品页面数据'
                return result
            if wanted and target != f'https://www.iesdouyin.com/share/video/{wanted}/':
                final, page = await self.network.page(f'https://www.iesdouyin.com/share/video/{wanted}/', share_cfg)
                item = hydration(page, wanted)
                if item:
                    result = normalize(item, source, final)
                    result['extractor'] = '作品分享页数据'
                    return result
            if not wanted:
                raise ValueError('没有找到作品 ID；链接可能已失效、不是单个作品或被平台验证拦截')
            try:
                result = await asyncio.to_thread(ytdlp_extract, f'https://www.douyin.com/video/{wanted}', cfg)
            except Exception:
                raise ValueError('抖音未返回作品数据。请在设置中更新本人浏览器 Cookie 后重试；也可能是作品不可见或平台接口已变化。') from None
            result['source_url'] = source
            result['extractor'] = 'yt-dlp 备用解析器'
            return result

    async def _probe_best(self, result, cfg):
        # Share hydration exposes only a small subset (and omits Live Photo videos /
        # native album audio / full-res download_url_list). The public mobile feed supplies them.
        if result['videos'] or result['images']:
            await self._extra_renditions(result, cfg)
        resources = [v for v in result['videos'] if v.get('via_playback_endpoint')]
        async def probe(resource):
            async with self.probe_slots:
                await self._probe_resource(resource, cfg)
        await asyncio.gather(*(probe(resource) for resource in resources))
        # Promote any playback redirect that actually resolved to an audio-only track (e.g. photo note BGM).
        result.setdefault('audios', [])
        seen_audio = {a['url'] for a in result['audios']}
        kept_videos = []
        for v in result['videos']:
            if v.get('_is_audio_redirect'):
                ext = v.get('_audio_ext') or 'mp3'
                if v['url'] not in seen_audio:
                    seen_audio.add(v['url'])
                    codec = {'mp3': 'MP3', 'm4a': 'AAC', 'ogg': 'OGG', 'webm': 'Opus'}.get(ext, ext.upper())
                    result['audios'].append({
                        'url': v['url'], 'backup_urls': [], 'width': 0, 'height': 0,
                        'bitrate': 0, 'size_bytes': v.get('size_bytes', 0),
                        'codec': codec, 'gear': 'native_audio', 'ext': ext,
                        'item_label': f'原生配乐 ({ext.upper()}·直下)',
                        'extract_audio': False, 'multi_clip': False,
                    })
                continue
            kept_videos.append(v)
        result['videos'] = kept_videos
        # Unreachable optional source candidates must not displace a usable file.
        result['videos'] = [v for v in result['videos']
            if v.get('gear') not in ('source_candidate', 'playback_candidate', '1080_candidate') or v.get('dimensions_verified')]
        # Different CDN hostnames and signed URLs can reference the same object.
        # Keep distinct codec/bitrate files, but never display the same file twice.
        unique = {}
        for resource in result['videos']:
            path = urlsplit(resource['url']).path
            key = ('object', path.split('/')[-2]) if '/video/tos/' in path and path.endswith('/') else ('url', resource['url'])
            old = unique.get(key)
            if old is None or (resource.get('dimensions_verified') and not old.get('dimensions_verified')):
                unique[key] = resource
        result['videos'] = list(unique.values())
        result['videos'].sort(key=lambda v: (v['width'] * v['height'], v['bitrate'], v['size_bytes']), reverse=True)
        if any(v.get('gear') == 'source_candidate' and not v.get('dimensions_verified') for v in resources):
            result['quality_note'] = '高清源入口本次未能验证，已保留其他可用档位；可点击强制刷新重试。'
        result['media_type'] = 'mixed' if (result['videos'] and result['images']) else ('images' if result['images'] else 'video')
        if not result['videos'] and not result['images'] and not result.get('audios'):
            raise ValueError('本次没有可验证的视频资源，请刷新重试')

    async def _extra_renditions(self, result, cfg):
        try:
            cached_item = result.get('_feed_item')
            aids = (1128,) if cached_item else (6383, 1128)
            items = await asyncio.gather(*(self._feed_item(result['video_id'], cfg, aid) for aid in aids), return_exceptions=True)
            if cached_item:
                items = [cached_item, *items]
            items = [item for item in items if isinstance(item, dict)]
            if not items:
                raise ValueError('详情未返回指定作品')
            seen = {v['url'] for v in result['videos']}
            seen_audio = {a['url'] for a in result.get('audios') or []}
            result.setdefault('audios', [])
            for item in items:
                try:
                    extra = normalize(item, result['source_url'], result['final_url'])
                except ValueError:
                    continue
                for resource in extra['videos']:
                    if resource['url'] not in seen:
                        result['videos'].append(resource)
                        seen.add(resource['url'])
                for audio in extra.get('audios') or []:
                    if audio['url'] not in seen_audio:
                        result['audios'].append(audio)
                        seen_audio.add(audio['url'])
                if extra.get('images') and len(extra['images']) >= len(result['images']):
                    extra_pixels = sum(im['width'] * im['height'] for im in extra['images'])
                    curr_pixels = sum(im['width'] * im['height'] for im in result['images'])
                    if extra_pixels > curr_pixels:
                        result['images'] = extra['images']
            result['rendition_note'] = ('已合并平台多个客户端返回的档位；平台响应可能因环境变化。' if len(items) > 1 else '部分补充画质接口暂不可用，已列出获取到的档位，可刷新重试。')
        except Exception:
            result['rendition_note'] = '补充画质接口暂不可用，当前列出已获取的全部档位，可刷新重试。'

    async def _feed_item(self, ident, cfg, aid=6383):
        response = None
        try:
            async with asyncio.timeout(5):
                if not re.fullmatch(r'\d{10,25}', ident):
                    return None
                response = await self.network.open(
                    f'https://api5-normal-c-hl.amemv.com/aweme/v1/feed/?aweme_id={ident}&aid={aid}',
                    cfg | {'cookie': '', 'user_agent': SHARE_USER_AGENT}, media=True)
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    body.extend(chunk)
                    if len(body) > 4 * 1024 * 1024:
                        raise ValueError('作品详情过大')
                return find_item(json.loads(body), ident)
        finally:
            if response is not None:
                await response.aclose()

    async def _probe_resource(self, resource, cfg):
        original_url = resource['url']
        try:
            async with asyncio.timeout(10):
                for candidate in [original_url, *resource.get('backup_urls', [])]:
                    resource['url'] = candidate
                    await self._probe_url(resource, cfg)
                    if resource.get('dimensions_verified'):
                        return
        except TimeoutError:
            pass
        resource['url'] = original_url

    async def _probe_url(self, resource, cfg):
        response = None
        try:
            # Source files often have moov at the tail. Two bounded reads avoid
            # downloading the entire HD file just to display dimensions.
            async with asyncio.timeout(10):
                response = await self.network.open(resource['url'], cfg, media=True)
                buffer = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    buffer.extend(chunk)
                    if len(buffer) >= 512 * 1024:
                        break
                resource.update(inspect_bytes(buffer))
                size = response.headers.get('content-length', '')
                if size.isdigit():
                    resource['size_bytes'] = int(size)
                final_url = str(response.url)
                content_type = (response.headers.get('content-type') or '').lower()
                audio_ext = _audio_ext_from_url(final_url)
                if not audio_ext and content_type.startswith('audio/'):
                    audio_ext = 'mp3' if 'mpeg' in content_type else ('m4a' if 'mp4' in content_type or 'aac' in content_type else 'ogg')
                if audio_ext:
                    resource['_is_audio_redirect'] = True
                    resource['_audio_ext'] = audio_ext
                    resource['url'] = final_url
                    await response.aclose()
                    response = None
                    return
                await response.aclose()
                response = None
                size = resource['size_bytes']
                if not resource.get('width') and size > len(buffer):
                    start = max(len(buffer), size - 512 * 1024)
                    response = await self.network.open(final_url, cfg, media=True, byte_range=(start, size - 1))
                    match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('content-range', ''))
                    if (response.status_code == 206 and match and
                            tuple(map(int, match.groups())) == (start, size - 1, size)):
                        tail = bytearray()
                        async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                            tail.extend(chunk)
                            if len(tail) >= size - start:
                                break
                        if len(tail) == size - start:
                            resource.update(inspect_ranges(buffer, tail, start, size))
                if resource.get('duration_seconds') and resource.get('size_bytes'):
                    resource['bitrate'] = round(resource['size_bytes'] * 8 / resource['duration_seconds'])
                if resource.get('width'):
                    resource['dimensions_verified'] = True
                    # Keep the final platform CDN URL so download need not repeat
                    # the playback redirect, which can change rendition or expire.
                    resource['url'] = final_url
        except (ValueError, OSError, TimeoutError):
            pass
        except Exception:
            # A failed optional probe must not discard a usable parsing result.
            pass
        finally:
            if response:
                await response.aclose()
