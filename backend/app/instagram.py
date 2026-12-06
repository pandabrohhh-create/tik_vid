import asyncio
import html
import json
import re
from urllib.parse import urlsplit

from .network import validate_url

IG_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
IG_APP_ID = '936619743392459'
IG_ASBD_ID = '359341'

DOC_HEADERS = {
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
    'Sec-Fetch-Dest': 'document',
    'Sec-Fetch-Mode': 'navigate',
    'Sec-Fetch-Site': 'none',
}

EMBED_HEADERS = {
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
    'Sec-Fetch-Dest': 'iframe',
    'Sec-Fetch-Mode': 'navigate',
    'Sec-Fetch-Site': 'cross-site',
}


def _int(value):
    try:
        return max(0, int(value or 0))
    except (ValueError, TypeError):
        return 0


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


def instagram_shortcode(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or '').lower()
    if not (host == 'instagram.com' or host.endswith('.instagram.com') or host == 'instagr.am' or host.endswith('.instagr.am')):
        return None
    match = re.match(r'^/(?:(?!share/)[^/]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]{5,64})(?:/|$)', parsed.path)
    if match:
        return match.group(1)
    return None


def shortcode_to_pk(shortcode):
    if not shortcode or any(ch not in IG_ALPHABET for ch in shortcode):
        return None
    # Private shortcodes append 28 characters after the 11-char base shortcode
    base = shortcode[:11] if len(shortcode) > 28 else shortcode
    num = 0
    for ch in base:
        num = num * 64 + IG_ALPHABET.index(ch)
    return str(num)


def _find_key(root, target):
    queue = [root]
    while queue:
        cur = queue.pop()
        if isinstance(cur, dict):
            if target in cur and cur[target] is not None:
                return cur[target]
            queue.extend(cur.values())
        elif isinstance(cur, list):
            queue.extend(cur)
    return None


def _extract_sjs_media(page_html):
    for raw in re.findall(r'<script\b[^>]*\bdata-sjs[^>]*>(\{.+?\})</script>', page_html, re.S):
        if not any(k in raw for k in ('xig_polaris_media', 'xdt_api__v1__media', 'xdt_shortcode_media')):
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        polaris = _find_key(data, 'xig_polaris_media')
        if isinstance(polaris, dict):
            inner = polaris.get('if_not_gated_logged_out')
            if isinstance(inner, dict):
                return inner
            if any(k in polaris for k in ('video_versions', 'image_versions2', 'carousel_media')):
                return polaris
        web_info = _find_key(data, 'xdt_api__v1__media__shortcode__web_info')
        if isinstance(web_info, dict) and isinstance(web_info.get('items'), list) and web_info['items']:
            return web_info['items'][0]
        gql = _find_key(data, 'xdt_shortcode_media')
        if isinstance(gql, dict):
            return gql
    return None


def _extract_embed_media(embed_html):
    match = re.search(r'"contextJSON":"((?:\\.|[^"\\])*)"', embed_html)
    if match:
        try:
            ctx = json.loads(json.loads('"' + match.group(1) + '"'))
            gql = (ctx.get('gql_data') or {}).get('shortcode_media')
            if isinstance(gql, dict):
                return gql
        except ValueError:
            pass
    match = re.search(r'window\.__additionalDataLoaded\([^,]+,(\{.*?\})\);', embed_html, re.S)
    if match:
        try:
            data = json.loads(match.group(1))
            media = data.get('shortcode_media') or (data.get('graphql') or {}).get('shortcode_media')
            if isinstance(media, dict):
                return media
        except ValueError:
            pass
    return None


def _pick_image_candidates(node):
    """Extract sorted image candidates (highest resolution first) from either REST/Polaris or GraphQL node."""
    raw = []
    iv2 = node.get('image_versions2')
    if isinstance(iv2, dict):
        for cand in iv2.get('candidates') or []:
            if isinstance(cand, dict):
                url = _valid_media(cand.get('url'))
                if url:
                    raw.append((url, _int(cand.get('width')), _int(cand.get('height'))))
    for res in node.get('display_resources') or []:
        if isinstance(res, dict):
            url = _valid_media(res.get('src'))
            if url:
                raw.append((url, _int(res.get('config_width')), _int(res.get('config_height'))))
    for key in ('display_url', 'display_uri'):
        url = _valid_media(node.get(key))
        if url:
            dims = node.get('dimensions') if isinstance(node.get('dimensions'), dict) else {}
            w = _int(node.get('original_width') or dims.get('width'))
            h = _int(node.get('original_height') or dims.get('height'))
            raw.append((url, w, h))

    if not raw:
        return None

    # Deduplicate keeping largest reported dimensions
    best_by_url = {}
    for url, w, h in raw:
        old = best_by_url.get(url)
        if old is None or w * h > old[0] * old[1]:
            best_by_url[url] = (w, h)
    ordered = sorted(best_by_url.items(), key=lambda kv: kv[1][0] * kv[1][1], reverse=True)
    primary_url, (width, height) = ordered[0]
    backups = [u for u, _ in ordered[1:]]

    # Pick a reasonable thumbnail/preview if available
    preview = primary_url
    for url, (w, h) in reversed(ordered):
        if w >= 320 or h >= 320:
            preview = url
            break

    return {
        'url': primary_url,
        'backup_urls': backups,
        'preview_url': preview,
        'ext': 'jpg',
        'width': width,
        'height': height,
    }


def _pick_video_versions(node, prefix=''):
    variants = []
    seen = set()

    def add(url, width=0, height=0, gear='', codec=''):
        clean = _valid_media(url)
        if not clean or clean in seen:
            return
        seen.add(clean)
        variants.append({
            'url': clean,
            'backup_urls': [],
            'width': _int(width),
            'height': _int(height),
            'bitrate': 0,
            'size_bytes': 0,
            'codec': codec or '未知',
            'gear': str(gear),
            'ext': 'mp4',
            'via_playback_endpoint': False,
            'platform_original': False,
            'item_label': prefix,
        })

    for ver in node.get('video_versions') or []:
        if isinstance(ver, dict):
            add(
                ver.get('url'),
                width=ver.get('width') or node.get('original_width'),
                height=ver.get('height') or node.get('original_height'),
                gear=ver.get('id') or ver.get('type') or '',
                codec=node.get('video_codec') or '',
            )
    if node.get('video_url'):
        dims = node.get('dimensions') if isinstance(node.get('dimensions'), dict) else {}
        add(
            node.get('video_url'),
            width=dims.get('width') or node.get('original_width'),
            height=dims.get('height') or node.get('original_height'),
            gear='video',
        )
    variants.sort(key=lambda v: v['width'] * v['height'], reverse=True)
    return variants


def normalize_instagram(media, source, final, shortcode, extractor='Instagram 页面数据'):
    if not isinstance(media, dict):
        raise ValueError('Instagram 未返回有效作品数据')

    videos = []
    images = []

    carousel = media.get('carousel_media')
    if not isinstance(carousel, list):
        edges = ((media.get('edge_sidecar_to_children') or {}).get('edges')
                 if isinstance(media.get('edge_sidecar_to_children'), dict) else None)
        if isinstance(edges, list):
            carousel = [e.get('node') for e in edges if isinstance(e, dict) and isinstance(e.get('node'), dict)]

    if isinstance(carousel, list) and carousel:
        vid_idx = 0
        for slide in carousel:
            if not isinstance(slide, dict):
                continue
            slide_videos = _pick_video_versions(slide, prefix=f'轮播视频 {vid_idx + 1}')
            if slide_videos:
                vid_idx += 1
                videos.extend(slide_videos)
            else:
                img = _pick_image_candidates(slide)
                if img:
                    images.append(img)
    else:
        single_videos = _pick_video_versions(media)
        if single_videos:
            videos.extend(single_videos)
        else:
            img = _pick_image_candidates(media)
            if img:
                images.append(img)

    if not videos and not images:
        raise ValueError('Instagram 作品数据中没有可下载的图片或视频资源')

    user = media.get('user') or media.get('owner') or {}
    username = user.get('username') or ''
    full_name = user.get('full_name') or ''
    author = f'{full_name} (@{username})' if full_name and username and full_name != username else (username or full_name or '未知作者')

    caption_text = ''
    caption = media.get('caption')
    if isinstance(caption, dict):
        caption_text = str(caption.get('text') or '')
    elif isinstance(caption, str):
        caption_text = caption
    if not caption_text and isinstance(media.get('edge_media_to_caption'), dict):
        edges = media['edge_media_to_caption'].get('edges') or []
        if edges and isinstance(edges[0], dict):
            caption_text = str((edges[0].get('node') or {}).get('text') or '')
    caption_text = re.sub(r'\s+', ' ', caption_text).strip()
    title = (caption_text[:80] + '…') if len(caption_text) > 80 else (caption_text or f'Instagram 作品 {shortcode}')

    cover_img = _pick_image_candidates(media)
    cover_url = (cover_img['preview_url'] if cover_img else None) or (images[0]['preview_url'] if images else None)
    media_type = 'mixed' if (videos and images) else ('images' if images else 'video')

    note = '已从 Instagram 提取可用图片与视频资源；直接保存，不转码。'
    if videos and images:
        note = f'该轮播帖包含 {len(images)} 张图片与 {len(videos)} 个视频资源；均可分别保存，不转码。'
    elif images:
        note = f'已提取 {len(images)} 张最高可用分辨率 Instagram 图片；直接保存，不转码。'

    return {
        'platform': 'instagram',
        'platform_name': 'Instagram',
        'video_id': str(media.get('code') or media.get('shortcode') or shortcode),
        'source_url': source,
        'final_url': final,
        'title': title,
        'author': author,
        'cover_url': cover_url,
        'media_type': media_type,
        'videos': videos,
        'images': images,
        'extractor': extractor,
        'quality_note': note,
    }


def _ytdlp_extract_instagram(canonical, cfg):
    import yt_dlp

    class Quiet:
        def debug(self, message): pass
        def warning(self, message): pass
        def error(self, message): pass

    with yt_dlp.YoutubeDL({
        'quiet': True, 'no_warnings': True, 'logger': Quiet(),
        'socket_timeout': 15, 'retries': 0, 'extractor_retries': 0,
        'proxy': '', 'cachedir': False,
        'http_headers': {'User-Agent': cfg['user_agent']},
    }) as ydl:
        if cfg.get('instagram_cookie'):
            from http.cookiejar import Cookie
            for entry in cfg['instagram_cookie'].split(';'):
                key, sep, value = entry.strip().partition('=')
                if sep and key:
                    ydl.cookiejar.set_cookie(Cookie(
                        0, key, value, None, False, '.instagram.com', True,
                        True, '/', True, True, None, True, None, None, {}, False,
                    ))
        info = ydl.extract_info(canonical, download=False)

    entries = info.get('entries') if info.get('_type') == 'playlist' else [info]
    videos = []
    seen = set()
    for idx, entry in enumerate(entries or [], start=1):
        if not isinstance(entry, dict):
            continue
        prefix = f'轮播视频 {idx}' if len(entries) > 1 else ''
        for fmt in entry.get('formats') or [entry]:
            url = _valid_media(fmt.get('url', ''))
            if (not url or url in seen or fmt.get('vcodec') == 'none' or fmt.get('acodec') == 'none'
                    or fmt.get('ext') != 'mp4' or fmt.get('protocol') not in (None, 'https', 'http')):
                continue
            seen.add(url)
            videos.append({
                'url': url,
                'backup_urls': [],
                'width': _int(fmt.get('width')),
                'height': _int(fmt.get('height')),
                'bitrate': _int((fmt.get('tbr') or 0) * 1000),
                'size_bytes': _int(fmt.get('filesize') or fmt.get('filesize_approx')),
                'codec': fmt.get('vcodec') or '未知',
                'gear': fmt.get('format_id', ''),
                'ext': 'mp4',
                'via_playback_endpoint': False,
                'platform_original': False,
                'item_label': prefix,
            })
    if not videos:
        raise ValueError('备用解析器未返回可直接保存的视频资源')
    videos.sort(key=lambda v: (v['width'] * v['height'], v['bitrate'], v['size_bytes']), reverse=True)
    return {
        'platform': 'instagram',
        'platform_name': 'Instagram',
        'video_id': str(info.get('id') or instagram_shortcode(canonical) or ''),
        'source_url': canonical,
        'final_url': canonical,
        'title': info.get('title') or 'Instagram 作品',
        'author': info.get('uploader') or info.get('channel') or '未知作者',
        'cover_url': _valid_media(info.get('thumbnail', '')),
        'media_type': 'video',
        'videos': videos,
        'images': [],
        'extractor': 'Instagram yt-dlp 备用解析',
        'quality_note': '已通过备用解析器提取可用视频资源；直接保存，不转码。',
    }


async def parse_instagram(network, source, cfg):
    resolved = source
    shortcode = instagram_shortcode(resolved)
    if not shortcode:
        resolved = await network.resolve_share(source, cfg, instagram_shortcode, extra_headers=DOC_HEADERS)
        shortcode = instagram_shortcode(resolved)
    if not shortcode:
        raise ValueError('未识别到 Instagram 帖子或 Reel 链接，请粘贴 /p/、/reel/ 或 /tv/ 作品链接')

    kind = 'reel' if '/reel' in urlsplit(resolved).path else 'p'
    canonical = f'https://www.instagram.com/{kind}/{shortcode}/'
    pk = shortcode_to_pk(shortcode)

    # 1. Authenticated Mobile/Web API when Instagram Cookie is configured
    if cfg.get('instagram_cookie') and pk:
        ig_cookie = cfg['instagram_cookie'].strip()
        if '=' not in ig_cookie and ';' not in ig_cookie:
            cfg = cfg | {'instagram_cookie': f'sessionid={ig_cookie}'}
        try:
            _, body = await network.page(
                f'https://i.instagram.com/api/v1/media/{pk}/info/',
                cfg,
                extra_headers={
                    'X-IG-App-ID': IG_APP_ID,
                    'X-ASBD-ID': IG_ASBD_ID,
                    'X-IG-WWW-Claim': '0',
                    'Referer': canonical,
                    'X-Requested-With': 'XMLHttpRequest',
                },
            )
            if body.lstrip().startswith('{'):
                payload = json.loads(body)
                items = payload.get('items')
                if isinstance(items, list) and items and isinstance(items[0], dict):
                    return normalize_instagram(items[0], source, canonical, shortcode, extractor='Instagram 登录接口')
        except (ValueError, OSError):
            pass
        except Exception:
            pass

    # 2. Direct page HTML <script data-sjs> extraction (works anonymously for public posts & carousels)
    try:
        final_url, page_html = await network.page(canonical, cfg, extra_headers=DOC_HEADERS)
        media = _extract_sjs_media(page_html)
        if media:
            return normalize_instagram(media, source, final_url, shortcode, extractor='Instagram 页面数据')
    except (ValueError, OSError):
        pass
    except Exception:
        pass

    # 3. Embed page fallback (/p/{shortcode}/embed/captioned/)
    try:
        embed_url = f'https://www.instagram.com/p/{shortcode}/embed/captioned/'
        _, embed_html = await network.page(embed_url, cfg, extra_headers=EMBED_HEADERS)
        media = _extract_embed_media(embed_html)
        if media:
            return normalize_instagram(media, source, canonical, shortcode, extractor='Instagram 嵌入页数据')
    except (ValueError, OSError):
        pass
    except Exception:
        pass

    # 4. yt-dlp fallback (videos/reels)
    try:
        result = await asyncio.to_thread(_ytdlp_extract_instagram, canonical, cfg)
        result['source_url'] = source
        return result
    except Exception:
        pass

    if cfg.get('instagram_cookie'):
        raise ValueError(
            'Instagram 未返回该帖子内容：帖子可能已删除、无权访问，或已保存的 Instagram Cookie 已过期，请更新后重试。'
        )
    raise ValueError(
        'Instagram 未返回该帖子内容：该帖子可能需要登录查看（年龄限制/私密账号/登录墙）、已失效，或当前节点被限流。请在右上角设置中填写本人 Instagram Cookie（含 sessionid）后重试。'
    )
