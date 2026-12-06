import html
import json
import random
import re
from urllib.parse import parse_qs, urlsplit

from .network import validate_url

MOBILE_UA = (
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
    'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1'
)


def _int(value):
    try:
        return max(0, int(value or 0))
    except (ValueError, TypeError):
        return 0


def _clean_text(value):
    if not isinstance(value, str):
        return ''
    text = re.sub(r'<br\s*/?>', ' ', value, flags=re.I)
    text = re.sub(r'<[^>]+>', '', text)
    text = html.unescape(text)
    return re.sub(r'\s+', ' ', text).strip()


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


def _codec_name(raw):
    text = str(raw or '').lower()
    if any(k in text for k in ('hev', 'hvc', '265', 'hevc')):
        return 'HEVC'
    if any(k in text for k in ('avc', '264')):
        return 'H.264'
    return str(raw) if raw else '未知'


def weibo_id(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or '').lower()
    if not (host == 'weibo.com' or host.endswith('.weibo.com') or host == 'weibo.cn' or host.endswith('.weibo.cn')):
        return None
    path = parsed.path
    for pattern in (
        r'^/(?:detail|status|statuses)/([A-Za-z0-9]{5,25})(?:/|$)',
        r'^/\d+/([A-Za-z0-9]{5,25})(?:/|$)',
    ):
        match = re.match(pattern, path)
        if match:
            return match.group(1)
    query = parse_qs(parsed.query)
    for key in ('weibo_id', 'mid', 'id'):
        val = query.get(key, [''])[0]
        if re.fullmatch(r'[A-Za-z0-9]{5,25}', val):
            return val
    return None


def weibo_tv_oid(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or '').lower()
    if not (host == 'weibo.com' or host.endswith('.weibo.com')):
        return None
    match = re.search(r'/(?:tv/show|show)/(\d+:\d+)', parsed.path)
    if match:
        return match.group(1)
    fid = parse_qs(parsed.query).get('fid', [''])[0]
    if re.fullmatch(r'\d+:\d+', fid):
        return fid
    return None


async def _ensure_visitor_cookies(network, cfg, force=False):
    if not force and any(c.name == 'SUB' and 'weibo.com' in (c.domain or '') for c in network.client.cookies.jar):
        return
    chrome_match = re.search(r'Chrome/(\d+)', cfg.get('user_agent', ''))
    chrome_ver = chrome_match.group(1) if chrome_match else '131'
    fp = json.dumps({
        'os': '1',
        'browser': f'Chrome{chrome_ver},0,0,0',
        'fonts': 'undefined',
        'screenInfo': '1920*1080*24',
        'plugins': '',
    }, separators=(',', ':'))
    visitor_headers = {'Referer': 'https://passport.weibo.com/visitor/visitor'}
    _, gen_text = await network.page(
        'https://passport.weibo.com/visitor/genvisitor',
        cfg,
        extra_headers=visitor_headers,
        method='POST',
        data={'cb': 'gen_callback', 'fp': fp},
    )
    match = re.search(r'gen_callback\((\{.*\})\)', gen_text, re.S)
    if not match:
        return
    payload = json.loads(match.group(1)).get('data') or {}
    tid = payload.get('tid')
    if not tid:
        return
    await network.page(
        'https://passport.weibo.com/visitor/visitor',
        cfg,
        extra_headers=visitor_headers,
        params={
            'a': 'incarnate',
            't': tid,
            'w': 3 if payload.get('new_tid') else 2,
            'c': f'{int(payload.get("confidence", 100)):03d}',
            'gc': '',
            'cb': 'cross_domain',
            'from': 'weibo',
            '_rand': str(random.random()),
        },
    )


def _extract_media_info_videos(media_info, urls_map=None, prefix=''):
    variants = []
    seen_urls = set()
    seen_sig = set()

    def add(url, width=0, height=0, bitrate=0, size_bytes=0, codec='', gear='', label=''):
        clean = _valid_media(url)
        if not clean or clean in seen_urls:
            return
        sig = (width, height, size_bytes, codec) if (width and height and size_bytes) else None
        if sig and sig in seen_sig:
            return
        seen_urls.add(clean)
        if sig:
            seen_sig.add(sig)
        item_label = f'{prefix} · {label}' if prefix and label else (prefix or label)
        variants.append({
            'url': clean,
            'backup_urls': [],
            'width': _int(width),
            'height': _int(height),
            'bitrate': _int(bitrate),
            'size_bytes': _int(size_bytes),
            'codec': _codec_name(codec),
            'gear': str(gear),
            'ext': 'mp4',
            'via_playback_endpoint': False,
            'platform_original': False,
            'item_label': item_label,
        })

    if isinstance(media_info, dict):
        for entry in media_info.get('playback_list') or []:
            info = entry.get('play_info') if isinstance(entry, dict) else None
            if not isinstance(info, dict):
                continue
            mime = str(info.get('mime') or '').lower()
            label = str(info.get('label') or '')
            quality_desc = str(info.get('quality_desc') or '')
            if mime.startswith('image/') or 'scrubber' in label.lower():
                continue
            if not quality_desc and _int(info.get('width')) <= 320 and not info.get('video_codecs'):
                continue
            add(
                info.get('url'),
                width=info.get('width'),
                height=info.get('height'),
                bitrate=info.get('bitrate'),
                size_bytes=info.get('size'),
                codec=info.get('video_codecs'),
                gear=label or quality_desc,
                label=quality_desc or label,
            )

        if not variants:
            # Mobile API or legacy fallback URLs
            candidates = []
            if isinstance(urls_map, dict):
                for key, val in urls_map.items():
                    candidates.append((key, val))
            for key in ('mp4_1080p_mp4', 'mp4_720p_mp4', 'hevc_mp4_720p', 'mp4_hd_url',
                        'h265_mp4_hd', 'stream_url_hd', 'stream_url', 'mp4_sd_url'):
                val = media_info.get(key)
                if val:
                    candidates.append((key, val))
            for key, url in candidates:
                if not isinstance(url, str):
                    continue
                width = height = 0
                tpl = re.search(r'template=(\d+)x(\d+)', url)
                if tpl:
                    width, height = int(tpl.group(1)), int(tpl.group(2))
                add(url, width=width, height=height, gear=key, label=key.replace('_mp4', '').upper())

    variants.sort(key=lambda v: (v['width'] * v['height'], v['bitrate'], v['size_bytes']), reverse=True)
    return variants


def _valid_livephoto(url):
    clean = _valid_media(url)
    if not clean:
        return None
    # Weibo sometimes emits empty placeholder URLs like "...livephoto=https%3A%2F%2Fus.sinaimg.cn%2F.mov"
    if re.search(r'(?:/|%2f)\.mov(?:$|[&#?])', clean, re.I):
        return None
    return clean


def _extract_pic_info_item(info):
    if not isinstance(info, dict):
        return None
    candidates = []
    width = height = 0
    for key in ('largest', 'mw2000', 'original', 'large', 'bmiddle', 'thumbnail'):
        entry = info.get(key)
        if isinstance(entry, dict):
            url = _valid_media(entry.get('url'))
            if url and url not in candidates:
                if not candidates:
                    width = _int(entry.get('width'))
                    height = _int(entry.get('height'))
                candidates.append(url)
    if not candidates:
        return None
    preview = candidates[0]
    for key in ('bmiddle', 'large', 'thumbnail'):
        entry = info.get(key)
        if isinstance(entry, dict):
            url = _valid_media(entry.get('url'))
            if url:
                preview = url
                break
    return {
        'url': candidates[0],
        'backup_urls': candidates[1:],
        'preview_url': preview,
        'ext': 'jpg',
        'width': width,
        'height': height,
    }


def normalize_weibo(data, source, final, extractor='微博作品接口'):
    if not isinstance(data, dict):
        raise ValueError('微博未返回有效作品数据')

    target = data
    retweet_note = ''

    def extract_from(status):
        videos = []
        images = []
        seen_video_urls = set()

        # 1. PC ajax pic_infos (ordered by pic_ids when present)
        pic_infos = status.get('pic_infos')
        if isinstance(pic_infos, dict) and pic_infos:
            ordered_ids = [pid for pid in (status.get('pic_ids') or []) if pid in pic_infos]
            for pid in pic_infos:
                if pid not in ordered_ids:
                    ordered_ids.append(pid)
            live_idx = 0
            for pid in ordered_ids:
                info = pic_infos[pid]
                img = _extract_pic_info_item(info)
                if img:
                    images.append(img)
                if isinstance(info, dict) and info.get('type') == 'livephoto':
                    lp_candidates = [u for u in (_valid_livephoto(info.get('video_hd')), _valid_livephoto(info.get('video'))) if u]
                    video_url = lp_candidates[0] if lp_candidates else None
                    if video_url and video_url not in seen_video_urls:
                        seen_video_urls.add(video_url)
                        live_idx += 1
                        videos.append({
                            'url': video_url,
                            'backup_urls': [u for u in lp_candidates[1:] if u != video_url],
                            'width': _int((info.get('largest') or info.get('original') or {}).get('width')),
                            'height': _int((info.get('largest') or info.get('original') or {}).get('height')),
                            'bitrate': 0,
                            'size_bytes': 0,
                            'codec': '未知',
                            'gear': 'livephoto',
                            'ext': 'mp4',
                            'via_playback_endpoint': False,
                            'platform_original': False,
                            'item_label': f'实况视频 {live_idx}',
                        })
        elif isinstance(status.get('pics'), list) and status.get('pics'):
            # Mobile API pics list
            for pic in status['pics']:
                if not isinstance(pic, dict):
                    continue
                large = pic.get('large') if isinstance(pic.get('large'), dict) else {}
                dl_url = _valid_media(large.get('url') or pic.get('url'))
                if not dl_url:
                    continue
                preview_url = _valid_media(pic.get('url')) or dl_url
                geo = large.get('geo') if isinstance(large.get('geo'), dict) else (pic.get('geo') if isinstance(pic.get('geo'), dict) else {})
                backup = []
                upgraded = re.sub(r'/(?:orj360|mw690|bmiddle)/', '/large/', dl_url)
                if upgraded != dl_url and _valid_media(upgraded):
                    backup.append(dl_url)
                    dl_url = upgraded
                images.append({
                    'url': dl_url,
                    'backup_urls': backup,
                    'preview_url': preview_url,
                    'ext': 'jpg',
                    'width': _int(geo.get('width')),
                    'height': _int(geo.get('height')),
                })
            for idx, lp_url in enumerate(status.get('live_photo') or [], start=1):
                clean = _valid_media(lp_url)
                if clean and clean not in seen_video_urls:
                    seen_video_urls.add(clean)
                    videos.append({
                        'url': clean,
                        'backup_urls': [],
                        'width': 0,
                        'height': 0,
                        'bitrate': 0,
                        'size_bytes': 0,
                        'codec': '未知',
                        'gear': 'livephoto',
                        'ext': 'mp4',
                        'via_playback_endpoint': False,
                        'platform_original': False,
                        'item_label': f'实况视频 {idx}',
                    })

        # 2. Mixed media posts (mix_media_info: multiple videos and/or images)
        mix_items = (status.get('mix_media_info') or {}).get('items') if isinstance(status.get('mix_media_info'), dict) else None
        if isinstance(mix_items, list) and mix_items:
            video_count = 0
            for entry in mix_items:
                if not isinstance(entry, dict):
                    continue
                entry_data = entry.get('data') if isinstance(entry.get('data'), dict) else {}
                if entry.get('type') == 'pic':
                    img = _extract_pic_info_item(entry_data)
                    if img and all(x['url'] != img['url'] for x in images):
                        images.append(img)
                elif entry.get('type') == 'video':
                    video_count += 1
                    extracted = _extract_media_info_videos(
                        entry_data.get('media_info'),
                        urls_map=entry_data.get('urls'),
                        prefix=f'视频 {video_count}',
                    )
                    for v in extracted:
                        if v['url'] not in seen_video_urls:
                            seen_video_urls.add(v['url'])
                            videos.append(v)

        # 3. Standard single video in page_info
        page_info = status.get('page_info') if isinstance(status.get('page_info'), dict) else {}
        if page_info.get('media_info') or page_info.get('urls'):
            extracted = _extract_media_info_videos(
                page_info.get('media_info'),
                urls_map=page_info.get('urls'),
            )
            for v in extracted:
                if v['url'] not in seen_video_urls:
                    seen_video_urls.add(v['url'])
                    videos.append(v)

        return videos, images

    videos, images = extract_from(target)
    if not videos and not images and isinstance(data.get('retweeted_status'), dict):
        target = data['retweeted_status']
        videos, images = extract_from(target)
        retweet_note = '（已自动提取原博媒体）'

    if not videos and not images:
        raise ValueError('该微博中未找到可下载的图片或视频（可能是纯文字微博、已删除或需登录后查看）')

    user = target.get('user') if isinstance(target.get('user'), dict) else {}
    raw_title = (
        _clean_text(target.get('text_raw') or target.get('text') or '')
        or _clean_text(((target.get('page_info') or {}).get('media_info') or {}).get('video_title') or '')
        or _clean_text((target.get('page_info') or {}).get('page_title') or '')
        or '微博作品'
    )
    title = (raw_title[:80] + '…') if len(raw_title) > 80 else raw_title
    author = (user.get('screen_name') or '未知博主') + retweet_note

    page_info = target.get('page_info') if isinstance(target.get('page_info'), dict) else {}
    cover = None
    page_pic = page_info.get('page_pic')
    if isinstance(page_pic, dict):
        cover = _valid_media(page_pic.get('url'))
    elif isinstance(page_pic, str):
        cover = _valid_media(page_pic)
    if not cover and images:
        cover = images[0].get('preview_url') or images[0]['url']

    media_type = 'mixed' if (videos and images) else ('images' if images else 'video')
    note = '已从微博接口提取可用原图与视频资源；直接保存，不转码。'
    if not videos and images:
        note = f'已提取 {len(images)} 张最高可用分辨率微博图片；直接保存，不转码。'
    elif videos and images:
        note = f'该微博包含 {len(images)} 张图片与 {len(videos)} 个视频/实况资源；均可分别保存，不转码。'

    return {
        'platform': 'weibo',
        'platform_name': '微博',
        'video_id': str(target.get('idstr') or target.get('id') or target.get('mid') or weibo_id(final) or ''),
        'source_url': source,
        'final_url': final,
        'title': title,
        'author': author,
        'cover_url': cover,
        'media_type': media_type,
        'videos': videos,
        'images': images,
        'extractor': extractor,
        'quality_note': note,
    }


def normalize_weibo_tv(playinfo, oid, source, final):
    if not isinstance(playinfo, dict):
        raise ValueError('微博视频页未返回播放数据')
    videos = _extract_media_info_videos(playinfo, urls_map=playinfo.get('urls'))
    if not videos:
        raise ValueError('微博视频页没有可下载的视频档位')
    title = _clean_text(playinfo.get('title') or playinfo.get('text') or '') or '微博视频'
    author = str(playinfo.get('author') or playinfo.get('nickname') or '未知博主')
    cover = _valid_media(playinfo.get('cover_image') or '')
    return {
        'platform': 'weibo',
        'platform_name': '微博',
        'video_id': str(playinfo.get('mid') or oid),
        'source_url': source,
        'final_url': final,
        'title': (title[:80] + '…') if len(title) > 80 else title,
        'author': author,
        'cover_url': cover,
        'media_type': 'video',
        'videos': videos,
        'images': [],
        'extractor': '微博视频页接口',
        'quality_note': '已从微博视频接口提取可用档位；直接保存，不转码。',
    }


async def parse_weibo(network, source, cfg):
    resolved = source
    wid = weibo_id(resolved)
    oid = weibo_tv_oid(resolved)
    if not wid and not oid:
        resolved = await network.resolve_share(source, cfg, lambda u: bool(weibo_id(u) or weibo_tv_oid(u)))
        wid = weibo_id(resolved)
        oid = weibo_tv_oid(resolved)

    if oid and not wid:
        if not cfg.get('weibo_cookie'):
            await _ensure_visitor_cookies(network, cfg)
        _, body = await network.page(
            f'https://weibo.com/tv/api/component?page=/tv/show/{oid}',
            cfg,
            extra_headers={
                'Referer': f'https://weibo.com/tv/show/{oid}',
                'X-Requested-With': 'XMLHttpRequest',
            },
            method='POST',
            data={'data': json.dumps({'Component_Play_Playinfo': {'oid': oid}})},
        )
        try:
            payload = json.loads(body)
            playinfo = (payload.get('data') or {}).get('Component_Play_Playinfo')
        except ValueError:
            playinfo = None
        if isinstance(playinfo, dict):
            return normalize_weibo_tv(playinfo, oid, source, resolved)
        raise ValueError('微博视频页未返回播放信息，请确认链接有效或配置微博 Cookie 后重试')

    if not wid:
        raise ValueError('未识别到微博作品 ID，请粘贴单条微博或微博视频链接')

    # 1. Primary: PC ajax/statuses/show (returns largest/mw2000 images, Live Photos, 1080p playback_list, mix_media_info)
    ajax_url = f'https://weibo.com/ajax/statuses/show?id={wid}'
    ajax_headers = {'Referer': 'https://weibo.com/', 'X-Requested-With': 'XMLHttpRequest'}
    try:
        if not cfg.get('weibo_cookie'):
            await _ensure_visitor_cookies(network, cfg)
        _, body = await network.page(ajax_url, cfg, extra_headers=ajax_headers)
        if not body.lstrip().startswith('{') and not cfg.get('weibo_cookie'):
            await _ensure_visitor_cookies(network, cfg, force=True)
            _, body = await network.page(ajax_url, cfg, extra_headers=ajax_headers)
        if body.lstrip().startswith('{'):
            data = json.loads(body)
            if data.get('ok') == 1 and (data.get('id') or data.get('idstr') or data.get('mid')):
                return normalize_weibo(data, source, resolved, extractor='微博 PC 接口')
    except (ValueError, OSError):
        pass
    except Exception:
        pass

    # 2. Fallback: m.weibo.cn/statuses/show (works anonymously without visitor handshake)
    mobile_cfg = cfg | {'user_agent': MOBILE_UA}
    _, body = await network.page(
        f'https://m.weibo.cn/statuses/show?id={wid}',
        mobile_cfg,
        extra_headers={
            'Referer': f'https://m.weibo.cn/detail/{wid}',
            'X-Requested-With': 'XMLHttpRequest',
        },
    )
    if not body.lstrip().startswith('{'):
        raise ValueError('微博接口被访客验证拦截，请稍后重试或在设置中填写微博 Cookie')
    payload = json.loads(body)
    if payload.get('ok') != 1 or not isinstance(payload.get('data'), dict):
        raise ValueError('微博未返回作品数据，该微博可能已删除、仅粉丝可见或需要微博 Cookie')
    return normalize_weibo(payload['data'], source, resolved, extractor='微博移动接口')
