import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit, urljoin

import httpx

DOUYIN_PAGE_DOMAINS = ('douyin.com', 'iesdouyin.com', 'amemv.com')
WEIBO_PAGE_DOMAINS = ('weibo.com', 'weibo.cn', 't.cn')
INSTAGRAM_PAGE_DOMAINS = ('instagram.com', 'instagr.am')
YOUTUBE_PAGE_DOMAINS = ('youtube.com', 'youtu.be', 'music.youtube.com')

PAGE_DOMAINS = DOUYIN_PAGE_DOMAINS + WEIBO_PAGE_DOMAINS + INSTAGRAM_PAGE_DOMAINS + YOUTUBE_PAGE_DOMAINS
MEDIA_DOMAINS = PAGE_DOMAINS + (
    'douyinvod.com', 'douyinpic.com', 'byteimg.com',
    'bytecdn.cn', 'bytecdn.com', 'pstatp.com', 'snssdk.com', 'ibytedtos.com',
    'bytedance.com', 'bytednsdoc.com', 'douyinstatic.com', 'toutiaovod.com',
    'ixigua.com', 'zjcdn.com', 'bytegoofy.com', 'sjxydc.com', 'ydycdn.cn',
    'sinaimg.cn', 'sinaimg.com', 'weibocdn.com', 'weibocdn.cn',
    'cdninstagram.com', 'fbcdn.net',
    'googlevideo.com', 'ytimg.com', 'ggpht.com', 'youtube-nocookie.com',
)

WEIBO_ALL_DOMAINS = WEIBO_PAGE_DOMAINS + ('sinaimg.cn', 'sinaimg.com', 'weibocdn.com', 'weibocdn.cn')
INSTAGRAM_ALL_DOMAINS = INSTAGRAM_PAGE_DOMAINS + ('cdninstagram.com', 'fbcdn.net')
YOUTUBE_ALL_DOMAINS = YOUTUBE_PAGE_DOMAINS + ('googlevideo.com', 'ytimg.com', 'ggpht.com', 'youtube-nocookie.com')

# Transparent TUN proxies (Clash / Mihomo / sing-box) return Fake-IP addresses
# for allowed public domains instead of real upstream IPs.
FAKE_IP_NETWORKS = (
    ipaddress.ip_network('198.18.0.0/15'),
    ipaddress.ip_network('fc00::/18'),
)


def is_allowed_ip(address):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_multicast:
        return False
    return ip.is_global or any(ip in network for network in FAKE_IP_NETWORKS)


def allowed_host(host, domains):
    return any(host == domain or host.endswith('.' + domain) for domain in domains)


def detect_platform(url):
    host = (urlsplit(url).hostname or '').lower()
    if allowed_host(host, DOUYIN_PAGE_DOMAINS):
        return 'douyin'
    if allowed_host(host, WEIBO_PAGE_DOMAINS):
        return 'weibo'
    if allowed_host(host, INSTAGRAM_PAGE_DOMAINS):
        return 'instagram'
    if allowed_host(host, YOUTUBE_PAGE_DOMAINS):
        return 'youtube'
    return None


def referer_for(host):
    if allowed_host(host, WEIBO_ALL_DOMAINS):
        return 'https://weibo.com/'
    if allowed_host(host, INSTAGRAM_ALL_DOMAINS):
        return 'https://www.instagram.com/'
    if allowed_host(host, YOUTUBE_ALL_DOMAINS):
        return 'https://www.youtube.com/'
    return 'https://www.douyin.com/'


def validate_url(url, media=False):
    parsed = urlsplit(url)
    host = (parsed.hostname or '').lower()
    try:
        valid_port = parsed.port in (None, 80, 443) or (
            media and allowed_host(host, ('ydycdn.cn',)) and parsed.port == 58001)
    except ValueError:
        valid_port = False
    if (parsed.scheme not in ('http', 'https') or not valid_port or parsed.username
            or parsed.password or not allowed_host(host, MEDIA_DOMAINS if media else PAGE_DOMAINS)):
        raise ValueError('仅支持抖音、微博、Instagram、YouTube 作品链接及受信任媒体域名' + (f'（未支持的域名：{host}）' if media else ''))
    return host


async def public_dns(host):
    addresses = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    if not addresses or any(not is_allowed_ip(item[4][0]) for item in addresses):
        raise ValueError('目标地址不是公网地址')


class Network:
    def __init__(self, transport=None, check_dns=True):
        self.check_dns = check_dns
        self.client = httpx.AsyncClient(transport=transport, follow_redirects=False,
            timeout=httpx.Timeout(20, connect=8), trust_env=False,
            limits=httpx.Limits(max_connections=12, max_keepalive_connections=8))
        # YouTube (and its googlevideo/ytimg CDNs) often requires the user's system/env proxy.
        self.proxy_client = httpx.AsyncClient(transport=transport, follow_redirects=False,
            timeout=httpx.Timeout(30, connect=10), trust_env=transport is None,
            limits=httpx.Limits(max_connections=12, max_keepalive_connections=8))

    async def close(self):
        await self.client.aclose()
        await self.proxy_client.aclose()

    async def open(self, url, cfg, media=False, stop_at=None, byte_range=None,
                   extra_headers=None, method='GET', data=None, params=None):
        current_method = method
        current_data = data
        current_params = params
        for _ in range(6):
            host = validate_url(url, media)
            use_proxy = allowed_host(host, YOUTUBE_ALL_DOMAINS)
            if self.check_dns and not use_proxy:
                await public_dns(host)
            headers = {'User-Agent': cfg['user_agent'], 'Referer': referer_for(host),
                       'Accept': '*/*', 'Accept-Encoding': 'identity'}
            if extra_headers:
                headers.update(extra_headers)
            if byte_range is not None:
                start, end = byte_range
                if not (0 <= start <= end):
                    raise ValueError('无效的媒体读取范围')
                headers['Range'] = f'bytes={start}-{end}'
            # Strictly scope each platform's login cookie to its own primary web host;
            # never forward cookies to CDNs, redirects off-platform, or passport endpoints.
            headers.pop('Cookie', None)
            if allowed_host(host, ('douyin.com',)) and cfg.get('cookie'):
                headers['Cookie'] = cfg['cookie']
            elif (allowed_host(host, ('weibo.com', 'weibo.cn'))
                  and host != 'passport.weibo.com' and cfg.get('weibo_cookie')):
                headers['Cookie'] = cfg['weibo_cookie']
            elif allowed_host(host, ('instagram.com',)) and cfg.get('instagram_cookie'):
                headers['Cookie'] = cfg['instagram_cookie']
            elif allowed_host(host, ('youtube.com', 'music.youtube.com')) and cfg.get('youtube_cookie'):
                raw_yt = cfg['youtube_cookie']
                if '\n' not in raw_yt and '\r' not in raw_yt:
                    headers['Cookie'] = raw_yt
            http_client = self.proxy_client if use_proxy else self.client
            req = http_client.build_request(current_method, url, headers=headers,
                                            data=current_data, params=current_params)
            response = await http_client.send(req, stream=True)
            if response.is_redirect:
                location = response.headers.get('location')
                await response.aclose()
                if not location:
                    raise ValueError('平台返回了无效的跳转')
                url = urljoin(url, location)
                current_method = 'GET'
                current_data = None
                current_params = None
                if stop_at and stop_at(url):
                    validate_url(url, media)
                    return url
                continue
            try:
                response.raise_for_status()
            except Exception:
                await response.aclose()
                raise
            return response
        raise ValueError('平台跳转次数过多')

    async def resolve_share(self, url, cfg, id_extractor, extra_headers=None):
        response = await self.open(url, cfg, stop_at=id_extractor, extra_headers=extra_headers)
        if isinstance(response, str):
            return response
        try:
            return str(response.url)
        finally:
            await response.aclose()

    async def page(self, url, cfg, extra_headers=None, method='GET', data=None, params=None):
        response = await self.open(url, cfg, extra_headers=extra_headers,
                                   method=method, data=data, params=params)
        try:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > 8 * 1024 * 1024:
                    raise ValueError('平台页面过大，停止解析')
            return str(response.url), body.decode('utf-8', errors='replace')
        finally:
            await response.aclose()
