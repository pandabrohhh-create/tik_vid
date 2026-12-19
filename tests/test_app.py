import asyncio
import json
import struct
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app import storage
from backend.app.downloader import Downloads, safe_name
from backend.app.main import app
from backend.app.network import Network, is_allowed_ip, public_dns, validate_url
from backend.app.parser import Parser, extract_url, hydration, normalize, video_id
from backend.app.mp4 import inspect_bytes

IDENT = '7420000000000000001'
SOURCE = f'https://www.douyin.com/video/{IDENT}'
CDN = 'https://test.douyinvod.com/video.mp4'
MP4 = b'\x00\x00\x00\x20ftypisom' + b'\x00' * 1024


def item():
    return {'aweme_id': IDENT, 'desc': '<测试> 视频', 'author': {'nickname': '作者'}, 'video': {
        'width': 1080, 'height': 1920,
        'play_addr': {'url_list': [CDN]},
        'bit_rate': [
            {'gear_name': '720', 'bit_rate': 900000, 'play_addr': {'width': 720, 'height': 1280, 'url_list': [CDN + '?720']}},
            {'gear_name': 'original', 'bit_rate': 3000000, 'play_addr': {'width': 1080, 'height': 1920, 'url_list': [CDN + '?1080']}}
        ]}}


def page(value=None):
    return '<script>window._ROUTER_DATA = ' + json.dumps({'loaderData': {'videoInfoRes': {'item_list': [value or item()]}}}) + ';</script>'


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, 'ROOT', tmp_path)
    monkeypatch.setattr(storage, 'DATA', tmp_path / 'data')
    return tmp_path


@pytest.mark.parametrize('url', [SOURCE, f'https://www.douyin.com/note/{IDENT}', f'https://www.douyin.com/?modal_id={IDENT}', f'https://www.iesdouyin.com/share/video/{IDENT}/'])
def test_ids(url):
    assert video_id(url) == IDENT


@pytest.mark.parametrize('url', ['http://127.0.0.1/', 'https://douyin.com.evil.com/a', 'https://a@douyin.com/', 'file:///abc', 'https://douyin.com:9999/a'])
def test_reject_arbitrary_urls(url):
    with pytest.raises(ValueError):
        validate_url(url, media=True)


def test_share_text():
    assert extract_url('复制打开抖音 https://v.douyin.com/AbC/。') == 'https://v.douyin.com/AbC/'


def test_hydration_and_quality():
    data = hydration(page(), IDENT)
    result = normalize(data, SOURCE, SOURCE)
    assert result['author'] == '作者'
    assert result['videos'][0]['height'] == 1920
    assert result['videos'][0]['bitrate'] == 3000000
    assert result['videos'][0]['platform_original'] is True
    assert next(v for v in result['videos'] if v['gear'] == '720')['height'] == 1280
    assert hydration(page(), '7499999999999999999') is None


def test_urlencoded_render_data():
    script = '<script id="RENDER_DATA" type="application/json">' + quote(json.dumps({'detail': item()})) + '</script>'
    assert hydration(script, IDENT)['aweme_id'] == IDENT


def test_no_fake_mp4_success():
    assert hydration('<a href="https://a.douyinvod.com/ad.mp4">ad</a>', IDENT) is None
    with pytest.raises(ValueError):
        normalize({'aweme_id': IDENT, 'video': {}}, SOURCE, SOURCE)


def test_album():
    result = normalize({'aweme_id': IDENT, 'images': [{'url_list': ['https://a.douyinpic.com/image.webp']}]}, SOURCE, SOURCE)
    assert result['media_type'] == 'images'
    assert len(result['images']) == 1


def test_cookie_scope_and_redirect():
    async def scenario():
        observed = []
        def handler(req):
            observed.append((req.url.host, req.headers.get('cookie')))
            if req.url.host == 'www.douyin.com':
                return httpx.Response(302, headers={'location': CDN})
            return httpx.Response(200, content=MP4)
        network = Network(httpx.MockTransport(handler), check_dns=False)
        response = await network.open(SOURCE, storage.DEFAULT | {'cookie': 'sessionid=secret'}, media=True)
        await response.aclose()
        await network.close()
        assert observed == [('www.douyin.com', 'sessionid=secret'), ('test.douyinvod.com', None)]
    asyncio.run(scenario())


def test_redirect_cannot_access_localhost():
    async def scenario():
        network = Network(httpx.MockTransport(lambda req: httpx.Response(302, headers={'location': 'http://127.0.0.1/private'})), check_dns=False)
        try:
            with pytest.raises(ValueError):
                await network.open(SOURCE, storage.DEFAULT)
        finally:
            await network.close()
    asyncio.run(scenario())


def test_cache_and_inflight_coalescing():
    async def scenario():
        calls = []
        async def handler(req):
            calls.append(req.url)
            await asyncio.sleep(.02)
            return httpx.Response(200, text=page())
        network = Network(httpx.MockTransport(handler), check_dns=False)
        parser = Parser(network)
        a, b = await asyncio.gather(parser.parse(SOURCE, storage.DEFAULT), parser.parse(SOURCE, storage.DEFAULT))
        c, cached = await parser.parse(SOURCE, storage.DEFAULT)
        assert len(calls) == 3 and cached and c['title'] == a[0]['title']
        c['videos'].clear()
        d, _ = await parser.parse(SOURCE, storage.DEFAULT)
        assert d['videos']
        await parser.parse(SOURCE, storage.DEFAULT, refresh=True)
        assert len(calls) == 6
        await network.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('value', ['../outside', str(storage.ROOT.parent / 'outside'), 'backend/tmp', 'data/media', '.venv/media', '.'])
def test_path_confinement(value):
    with pytest.raises(ValueError):
        storage.inside_root(value)


def test_atomic_download_and_history(local):
    async def scenario():
        network = Network(httpx.MockTransport(lambda req: httpx.Response(200, content=MP4)), check_dns=False)
        downloader = Downloads(network)
        result = normalize(item(), SOURCE, SOURCE)
        a = downloader.create(result, result['videos'][0], 'video', storage.config())
        b = downloader.create(result, result['videos'][0], 'video', storage.config())
        await asyncio.gather(*list(downloader.tasks.values()))
        assert a['state'] == b['state'] == 'completed'
        assert a['filename'] != b['filename']
        assert (local / a['filename']).read_bytes() == MP4
        assert len(storage.history()) == 2
        assert not list((local / 'downloads').glob('*.part'))
        await network.close()
    asyncio.run(scenario())


def test_html_is_not_saved_as_video(local):
    async def scenario():
        network = Network(httpx.MockTransport(lambda req: httpx.Response(200, text='<html>verification required</html>')), check_dns=False)
        downloader = Downloads(network)
        result = normalize(item(), SOURCE, SOURCE)
        job = downloader.create(result, result['videos'][0], 'video', storage.config())
        await asyncio.gather(*list(downloader.tasks.values()))
        assert job['state'] == 'failed'
        assert not list((local / 'downloads').iterdir())
        assert storage.history() == []
        await network.close()
    asyncio.run(scenario())


def test_api_security_and_cookie_redaction(local):
    with TestClient(app) as client:
        assert client.get('/api/health').status_code == 200
        assert client.get('/api/history', headers={'Origin': 'https://evil.test'}).status_code == 403
        assert client.get('/api/settings', headers={'Host': 'evil.test'}).status_code == 403
        assert client.post('/api/parse', content='text').status_code == 415
        settings = storage.DEFAULT | {'cookie': 'sessionid=secret'}
        assert client.put('/api/settings', json=settings).status_code == 200
        visible = client.get('/api/settings').json()
        assert visible['has_cookie'] and 'secret' not in json.dumps(visible)
        assert client.put('/api/settings', json=storage.DEFAULT | {'download_dir': '../escape'}).status_code == 400
        assert client.post('/api/download', json={'result_id': 'fake', 'resource_id': 'v0'}).status_code == 410


def test_reserved_windows_names():
    assert safe_name('CON') == '_CON'
    assert '/' not in safe_name('../../test')


def test_mp4_dimensions_and_duration():
    def box(kind, data):
        return struct.pack('>I4s', len(data) + 8, kind) + data
    tkhd = bytearray(84)
    tkhd[-44:-8] = struct.pack('>9i', 65536, 0, 0, 0, 65536, 0, 0, 0, 1073741824)
    tkhd[-8:] = struct.pack('>II', 720 << 16, 1280 << 16)
    mvhd = bytearray(20)
    mvhd[12:20] = struct.pack('>II', 1000, 11267)
    data = box(b'ftyp', b'isom0000') + box(b'moov', box(b'mvhd', mvhd) + box(b'trak', box(b'tkhd', tkhd)))
    assert inspect_bytes(data) == {'width': 720, 'height': 1280, 'duration_seconds': 11.267}
    tkhd[-44:-8] = struct.pack('>9i', 0, 65536, 0, -65536, 0, 0, 0, 0, 1073741824)
    assert inspect_bytes(box(b'moov', box(b'trak', box(b'tkhd', tkhd))))['width'] == 1280
    assert inspect_bytes(b'not an mp4') == {}


def test_share_play_endpoint_is_not_falsely_original():
    payload = item()
    payload['video'] = {'width': 958, 'height': 1702, 'play_addr': {'url_list': [
        'https://aweme.snssdk.com/aweme/v1/playwm/?video_id=test&ratio=720p&logo_name=test']}}
    result = normalize(payload, SOURCE, SOURCE)
    variant = result['videos'][0]
    assert '/play/?' in variant['url'] and 'ratio=original' in variant['url']
    assert 'logo_name' not in variant['url']
    assert not variant['platform_original'] and variant['height'] == 0


def test_short_link_stops_before_desktop_page():
    async def scenario():
        seen = []
        def handler(req):
            seen.append(str(req.url))
            return httpx.Response(302, headers={'location': SOURCE})
        network = Network(httpx.MockTransport(handler), check_dns=False)
        assert await network.resolve_share('https://v.douyin.com/test/', storage.DEFAULT, video_id) == SOURCE
        assert len(seen) == 1
        await network.close()
    asyncio.run(scenario())


def test_api_parse_and_opaque_download(local):
    from backend.app import main as module
    async def scenario_page(url, cfg):
        return url, page()
    with TestClient(app) as client:
        app.state.network.page = scenario_page
        response = client.post('/api/parse', json={'text': SOURCE})
        assert response.status_code == 200
        payload = response.json()
        assert '最佳可用' in payload['videos'][0]['label']
        assert '平台标称' in payload['videos'][0]['label']
        assert 'url' not in payload['videos'][0] and 'backup_urls' not in payload['videos'][0]
        assert client.post('/api/download', json={'result_id': payload['id'], 'resource_id': 'malicious'}).status_code == 404
        assert client.post('/api/parse', json={'text': 'https://127.0.0.1/'}).status_code == 400


def test_download_cancellation_removes_partial(local):
    async def scenario():
        gate = asyncio.Event()
        class Slow(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield MP4 * 300
                gate.set()
                await asyncio.sleep(30)
        network = Network(httpx.MockTransport(lambda req: httpx.Response(200, stream=Slow())), check_dns=False)
        downloader = Downloads(network)
        result = normalize(item(), SOURCE, SOURCE)
        job = downloader.create(result, result['videos'][0], 'video', storage.config())
        await gate.wait()
        downloader.cancel(job['id'])
        await downloader.close()
        assert job['state'] == 'cancelled'
        assert not list((local / 'downloads').iterdir())
        await network.close()
    asyncio.run(scenario())


def source_item():
    payload = item()
    payload['video'] = {'width': 958, 'height': 1702,
        'download_addr': {'uri': 'v2700testmedia12345', 'url_list': [CDN + '?watermark=1']},
        'play_addr': {'uri': 'v2700testmedia12345', 'url_list': [
            'https://aweme.snssdk.com/aweme/v1/playwm/?video_id=v2700testmedia12345&ratio=720p']}}
    return payload


def test_source_candidate_uses_platform_id_not_watermarked_download():
    result = normalize(source_item(), SOURCE, SOURCE)
    source = next(v for v in result['videos'] if v['gear'] == 'source_candidate')
    assert 'ratio=default' in source['url']
    assert source['width'] == source['height'] == 0
    assert not source['platform_original']
    assert all('watermark=1' not in v['url'] for v in result['videos'])
    assert len([v for v in result['videos'] if v['gear'] == 'source_candidate']) == 1
    payload = source_item()
    for address in payload['video'].values():
        if isinstance(address, dict):
            address['uri'] = 'https://evil.test/path'
    assert not any(v['gear'] == 'source_candidate' for v in normalize(payload, SOURCE, SOURCE)['videos'])


def tail_video(width, height):
    def box(kind, data):
        return struct.pack('>I4s', len(data) + 8, kind) + data
    tkhd = bytearray(84)
    tkhd[-44:-8] = struct.pack('>9i', 65536, 0, 0, 0, 65536, 0, 0, 0, 1073741824)
    tkhd[-8:] = struct.pack('>II', width << 16, height << 16)
    mvhd = bytearray(20)
    mvhd[12:20] = struct.pack('>II', 1000, 11225)
    return (box(b'ftyp', b'isom0000') + box(b'mdat', bytes(1200000)) +
        box(b'moov', box(b'mvhd', mvhd) + box(b'trak', box(b'tkhd', tkhd))))


@pytest.mark.parametrize('valid_range', [True, False])
def test_hd_tail_probe_sorts_actual_quality_and_rejects_invalid_range(valid_range):
    async def scenario():
        hd, sd = tail_video(958, 1702), tail_video(720, 1280)
        reads = []
        def handler(req):
            if req.url.host == 'aweme.snssdk.com':
                quality = 'hd' if req.url.params['ratio'] == 'default' else 'sd'
                return httpx.Response(302, headers={'location': CDN + '?' + quality})
            data = hd if req.url.query == b'hd' else sd
            if 'range' in req.headers:
                reads.append(req.headers['range'])
                start, end = map(int, req.headers['range'][6:].split('-'))
                header = f'bytes {start}-{end}/{len(data)}' if valid_range else 'bytes 0-100/101'
                return httpx.Response(206, headers={'content-range': header}, content=data[start:end+1])
            return httpx.Response(200, content=data)
        network = Network(httpx.MockTransport(handler), check_dns=False)
        result = normalize(source_item(), SOURCE, SOURCE)
        await Parser(network)._probe_best(result, storage.DEFAULT)
        if valid_range:
            assert result['videos'][0]['width'] == 958
            assert result['videos'][0]['dimensions_verified']
            assert result['videos'][0]['size_bytes'] == len(hd)
            assert result['videos'][0]['url'] == CDN + '?hd'
        else:
            assert all(v['gear'] != 'source_candidate' for v in result['videos'])
            assert '未能验证' in result['quality_note']
        assert len(reads) == 4
        await network.close()
    asyncio.run(scenario())


def test_cdn_special_port_is_narrowly_scoped():
    assert validate_url('https://6fca1c2c.ydycdn.cn:58001/video', media=True)
    for url in ('https://douyin.com:58001/', 'https://ydycdn.cn.evil.test:58001/', 'https://ydycdn.cn:58002/'):
        with pytest.raises(ValueError):
            validate_url(url, media=True)
    with pytest.raises(ValueError):
        validate_url('https://6fca1c2c.ydycdn.cn:58001/video')


def test_all_renditions_merge_exact_feed_item_and_preserve_codecs():
    async def scenario():
        source = normalize(source_item(), SOURCE, SOURCE)
        feed = item()
        feed['video']['bit_rate'] = [
            {'gear_name': str(i), 'is_h265': 1, 'bit_rate': 100000 + i,
             'play_addr': {'width': 540 + i, 'height': 960 + i, 'data_size': 400000 + i,
                 'url_list': [CDN + f'?rate={i}', 'https://aweme.snssdk.com/aweme/v1/play/?video_id=backup']}}
            for i in range(6)]
        unrelated = item(); unrelated['aweme_id'] = '7429999999999999999'
        unrelated['desc'] = 'wrong recommendation'
        requests = []
        def handler(req):
            requests.append(req)
            selected = feed if req.url.params['aid'] == '6383' else item()
            if req.url.params['aid'] == '1128':
                selected['video']['bit_rate'] = [{'gear_name': '1080', 'bit_rate': 999, 'play_addr': {'width': 1080, 'height': 1918, 'url_list': [CDN + '?1080']}}]
            return httpx.Response(200, json={'aweme_list': [unrelated, selected]})
        network = Network(httpx.MockTransport(handler), check_dns=False)
        parser = Parser(network)
        await parser._extra_renditions(source, storage.DEFAULT | {'cookie': 'sessionid=secret'})
        rates = [v for v in source['videos'] if 'rate=' in v['url']]
        assert len(rates) == 6
        assert any(v['width'] == 1080 for v in source['videos'])
        assert {req.url.params['aid'] for req in requests} == {'6383', '1128'}
        assert all(v['codec'] == 'HEVC' and v['height'] >= 960 for v in rates)
        assert all(not v['via_playback_endpoint'] for v in rates)
        assert requests[0].headers.get('cookie') is None
        assert source['title'] != 'wrong recommendation'
        source['video_id'] = '7411111111111111111'
        await parser._extra_renditions(source, storage.DEFAULT)
        assert '暂不可用' in source['rendition_note']
        await network.close()
    asyncio.run(scenario())


def test_gallery_preview_uses_only_registered_image(local):
    async def fake_page(url, cfg):
        album = {'aweme_id': IDENT, 'images': [{'url_list': ['https://a.douyinpic.com/one.png'], 'width': 600, 'height': 800}]}
        return url, page(album)
    with TestClient(app) as client:
        app.state.network.page = fake_page
        called = []
        async def fake_open(url, cfg, **kwargs):
            called.append(url)
            return httpx.Response(200, content=b'\x89PNG\r\n\x1a\n' + bytes(32), request=httpx.Request('GET', url))
        app.state.network.open = fake_open
        parsed = client.post('/api/parse', json={'text': SOURCE}).json()
        called.clear()
        resource = parsed['images'][0]
        response = client.get(f"/api/preview/{parsed['id']}/{resource['id']}")
        assert response.status_code == 200
        assert response.headers['content-type'] == 'image/png'
        assert called == ['https://a.douyinpic.com/one.png']
        assert client.get(f"/api/preview/{parsed['id']}/unknown").status_code == 404
        assert client.get('/api/preview/not-registered/i0').status_code == 410
        assert len(called) == 1


def test_gallery_prefers_small_display_image_but_downloads_original():
    result = normalize({'aweme_id': IDENT, 'images': [{'width': 1080, 'height': 1440,
        'display_image': {'url_list': ['https://a.douyinpic.com/preview.webp']},
        'origin_image': {'url_list': ['https://b.douyinpic.com/original.jpeg']}}]}, SOURCE, SOURCE)
    assert result['images'][0]['preview_url'] == 'https://a.douyinpic.com/preview.webp'
    assert result['images'][0]['url'] == 'https://b.douyinpic.com/original.jpeg'
    assert 'preview_url' not in __import__('backend.app.main', fromlist=['public_result']).public_result({'images': [result['images'][0]], 'videos': []})['images'][0]


@pytest.mark.parametrize('addr', ['1.1.1.1', '2606:4700:4700::1111', '198.18.0.22', '198.19.255.254', '::ffff:198.18.0.22', 'fc00::1'])
def test_allowed_ip_accepts_public_and_tun_fake_ip(addr):
    assert is_allowed_ip(addr)


@pytest.mark.parametrize('addr', ['127.0.0.1', '10.0.0.1', '172.16.0.1', '192.168.1.1', '169.254.169.254', '0.0.0.0', '224.0.0.1', '::1', '::ffff:127.0.0.1', 'fd00::1', 'fe80::1', 'fe80::1%12'])
def test_allowed_ip_rejects_local_and_private_ranges(addr):
    assert not is_allowed_ip(addr)


def test_public_dns_accepts_fake_ip_and_rejects_private(monkeypatch):
    async def scenario():
        loop = asyncio.get_running_loop()
        async def fake_resolve(host, *args, **kwargs):
            ip = '198.18.0.22' if host == 'v.douyin.com' else '127.0.0.1'
            return [(2, 1, 0, '', (ip, 0))]
        monkeypatch.setattr(loop, 'getaddrinfo', fake_resolve)
        await public_dns('v.douyin.com')
        with pytest.raises(ValueError, match='目标地址不是公网地址'):
            await public_dns('evil.douyin.com')
    asyncio.run(scenario())


def test_weibo_url_and_normalization():
    from backend.app.weibo import normalize_weibo, weibo_id, weibo_tv_oid
    assert weibo_id('https://weibo.com/5073082650/RqC5P9dzn') == 'RqC5P9dzn'
    assert weibo_id('https://m.weibo.cn/detail/5363429612197117') == '5363429612197117'
    assert weibo_tv_oid('https://weibo.com/tv/show/1034:5120560485826576') == '1034:5120560485826576'
    sample = {
        'ok': 1, 'idstr': '5363429612197117', 'text_raw': '测试微博 <a href="#">#标签#</a>',
        'user': {'screen_name': '测试博主'},
        'pic_ids': ['p1', 'p2'],
        'pic_infos': {
            'p1': {
                'type': 'pic',
                'bmiddle': {'url': 'https://wx1.sinaimg.cn/wap360/p1.jpg', 'width': 360, 'height': 270},
                'largest': {'url': 'https://wx1.sinaimg.cn/large/p1.jpg', 'width': 1917, 'height': 1438},
            },
            'p2': {
                'type': 'livephoto',
                'bmiddle': {'url': 'https://wx2.sinaimg.cn/wap360/p2.jpg', 'width': 360, 'height': 270},
                'largest': {'url': 'https://wx2.sinaimg.cn/large/p2.jpg', 'width': 1080, 'height': 810},
                'video_hd': 'https://video.weibo.com/media/play?livephoto=https%3A%2F%2Fus.sinaimg.cn%2F.mov',
                'video': 'https://video.weibo.com/media/play?livephoto=https%3A%2F%2Fus.sinaimg.cn%2Fabc.mov',
            },
        },
        'page_info': {
            'media_info': {
                'playback_list': [
                    {'play_info': {'url': 'https://f.video.weibocdn.com/hd.mp4', 'mime': 'video/mp4', 'quality_desc': '高清', 'label': 'mp4_1080p', 'width': 1920, 'height': 1080, 'size': 2048000, 'bitrate': 2500000, 'video_codecs': 'avc1.640032'}},
                    {'play_info': {'url': 'https://wx1.sinaimg.cn/scrubber.jpg', 'mime': 'image/jpeg', 'label': 'scrubber_hd', 'width': 320, 'height': 180}},
                ]
            }
        }
    }
    result = normalize_weibo(sample, 'https://weibo.com/5073082650/RqC5P9dzn', 'https://weibo.com/5073082650/RqC5P9dzn')
    assert result['platform'] == 'weibo'
    assert result['media_type'] == 'mixed'
    assert len(result['images']) == 2
    assert result['images'][0]['url'] == 'https://wx1.sinaimg.cn/large/p1.jpg'
    assert result['images'][0]['preview_url'] == 'https://wx1.sinaimg.cn/wap360/p1.jpg'
    assert len(result['videos']) == 2
    assert any(v['width'] == 1920 and v['codec'] == 'H.264' for v in result['videos'])
    assert any(v['gear'] == 'livephoto' for v in result['videos'])


def test_instagram_url_and_normalization():
    from backend.app.instagram import _extract_embed_media, _extract_sjs_media, instagram_shortcode, normalize_instagram, shortcode_to_pk
    assert instagram_shortcode('https://www.instagram.com/p/Dft6-1AnZzq/?utm_source=ig_web_copy_link') == 'Dft6-1AnZzq'
    assert instagram_shortcode('https://www.instagram.com/reel/Chunk8-jurw/') == 'Chunk8-jurw'
    assert instagram_shortcode('https://www.instagram.com/user/p/BQ0eAlwhDrw/') == 'BQ0eAlwhDrw'
    assert shortcode_to_pk('Chunk8-jurw') == '2913440072144448240'

    polaris = {
        'code': 'BQ0eAlwhDrw',
        'user': {'username': 'instagram', 'full_name': 'Instagram'},
        'caption': {'text': 'Mixed carousel post'},
        'image_versions2': {'candidates': [
            {'url': 'https://scontent-lax3-1.cdninstagram.com/v/cover.jpg', 'width': 640, 'height': 640},
        ]},
        'carousel_media': [
            {'image_versions2': {'candidates': [
                {'url': 'https://scontent-lax3-1.cdninstagram.com/v/photo_hi.jpg', 'width': 1080, 'height': 1350},
                {'url': 'https://scontent-lax3-1.cdninstagram.com/v/photo_lo.jpg', 'width': 480, 'height': 600},
            ]}},
            {'video_versions': [
                {'url': 'https://scontent-lax3-2.cdninstagram.com/o1/v/clip.mp4', 'width': 720, 'height': 1280, 'type': 101},
            ]},
        ],
    }
    sjs_html = '<script type="application/json" data-sjs>' + json.dumps({'data': {'xig_polaris_media': {'if_not_gated_logged_out': polaris}}}) + '</script>'
    extracted = _extract_sjs_media(sjs_html)
    assert extracted is not None
    result = normalize_instagram(extracted, 'https://www.instagram.com/p/BQ0eAlwhDrw/', 'https://www.instagram.com/p/BQ0eAlwhDrw/', 'BQ0eAlwhDrw')
    assert result['platform'] == 'instagram'
    assert result['media_type'] == 'mixed'
    assert len(result['images']) == 1 and result['images'][0]['url'].endswith('photo_hi.jpg')
    assert result['images'][0]['preview_url'].endswith('photo_lo.jpg')
    assert len(result['videos']) == 1 and result['videos'][0]['url'].endswith('clip.mp4')

    ctx = json.dumps({'gql_data': {'shortcode_media': {
        'shortcode': 'TestCode123', 'owner': {'username': 'alice'},
        'display_url': 'https://scontent.cdninstagram.com/v/one.jpg', 'dimensions': {'width': 1080, 'height': 1080},
    }}})
    embed_html = '{"contextJSON":' + json.dumps(ctx) + '}'
    emb = _extract_embed_media(embed_html)
    assert emb['shortcode'] == 'TestCode123'


def test_per_platform_cookie_isolation():
    async def scenario():
        observed = []
        def handler(req):
            observed.append((req.url.host, req.headers.get('cookie'), req.headers.get('referer')))
            return httpx.Response(200, content=MP4)
        network = Network(httpx.MockTransport(handler), check_dns=False)
        cfg = storage.DEFAULT | {'cookie': 'dy=1', 'weibo_cookie': 'wb=2', 'instagram_cookie': 'ig=3'}
        for url in (
            'https://weibo.com/ajax/statuses/show?id=RqC5P9dzn',
            'https://wx1.sinaimg.cn/large/abc.jpg',
            'https://www.instagram.com/p/Chunk8-jurw/',
            'https://scontent-lax3-1.cdninstagram.com/v/a.jpg',
        ):
            r = await network.open(url, cfg, media=True)
            await r.aclose()
        await network.close()
        assert observed == [
            ('weibo.com', 'wb=2', 'https://weibo.com/'),
            ('wx1.sinaimg.cn', None, 'https://weibo.com/'),
            ('www.instagram.com', 'ig=3', 'https://www.instagram.com/'),
            ('scontent-lax3-1.cdninstagram.com', None, 'https://www.instagram.com/'),
        ]
    asyncio.run(scenario())


def test_settings_redacts_all_platform_cookies(local):
    with TestClient(app) as client:
        res = client.put('/api/settings', json=storage.DEFAULT | {
            'cookie': 'dy=secret1', 'weibo_cookie': 'wb=secret2',
            'instagram_cookie': 'baretoken3', 'youtube_cookie': 'SAPISID=ytsecret4'
        })
        assert res.status_code == 200
        visible = res.json()
        assert (visible['has_cookie'] and visible['has_weibo_cookie']
                and visible['has_instagram_cookie'] and visible['has_youtube_cookie'])
        dumped = json.dumps(visible)
        assert 'secret1' not in dumped and 'secret2' not in dumped and 'baretoken3' not in dumped and 'ytsecret4' not in dumped
        assert storage.config()['instagram_cookie'] == 'sessionid=baretoken3'
        assert storage.config()['youtube_cookie'] == 'SAPISID=ytsecret4'


def test_youtube_url_and_8k_to_low_res_normalization():
    from backend.app.main import public_result
    from backend.app.youtube import normalize_youtube, youtube_id

    test_url = 'https://www.youtube.com/watch?v=bze5bt2K6uE&list=RDbze5bt2K6uE&start_radio=1'
    assert youtube_id(test_url) == 'bze5bt2K6uE'
    assert youtube_id('https://youtu.be/bze5bt2K6uE?si=abc') == 'bze5bt2K6uE'
    assert youtube_id('https://www.youtube.com/shorts/bze5bt2K6uE') == 'bze5bt2K6uE'
    assert youtube_id('https://music.youtube.com/watch?v=bze5bt2K6uE') == 'bze5bt2K6uE'
    assert extract_url(f'分享一个8K视频 {test_url}') == test_url

    sample_info = {
        'id': 'bze5bt2K6uE',
        'title': '8K HDR Demo Video',
        'uploader': 'Demo Channel',
        'thumbnail': 'https://i.ytimg.com/vi/bze5bt2K6uE/maxresdefault.jpg',
        'formats': [
            # Audio tracks
            {'format_id': '140', 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'abr': 128, 'filesize': 3_000_000, 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=140'},
            {'format_id': '251', 'ext': 'webm', 'vcodec': 'none', 'acodec': 'opus', 'abr': 160, 'filesize': 3_500_000, 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=251'},
            # 8K AV1 & 8K VP9
            {'format_id': '571', 'ext': 'mp4', 'vcodec': 'av01.0.16M.08', 'acodec': 'none', 'width': 7680, 'height': 4320, 'fps': 60, 'vbr': 45000, 'filesize': 900_000_000, 'dynamic_range': 'HDR10', 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=571'},
            {'format_id': '272', 'ext': 'webm', 'vcodec': 'vp9', 'acodec': 'none', 'width': 7680, 'height': 4320, 'fps': 60, 'vbr': 50000, 'filesize': 950_000_000, 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=272'},
            # 4K / 2K / 1080p / 720p / 480p / 360p muxed / 144p
            {'format_id': '315', 'ext': 'webm', 'vcodec': 'vp9', 'acodec': 'none', 'width': 3840, 'height': 2160, 'fps': 60, 'vbr': 18000, 'filesize': 350_000_000, 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=315'},
            {'format_id': '308', 'ext': 'webm', 'vcodec': 'vp9', 'acodec': 'none', 'width': 2560, 'height': 1440, 'fps': 60, 'vbr': 9000, 'filesize': 180_000_000, 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=308'},
            {'format_id': '137', 'ext': 'mp4', 'vcodec': 'avc1.640028', 'acodec': 'none', 'width': 1920, 'height': 1080, 'fps': 30, 'vbr': 4000, 'filesize': 80_000_000, 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=137'},
            {'format_id': '136', 'ext': 'mp4', 'vcodec': 'avc1.4d401f', 'acodec': 'none', 'width': 1280, 'height': 720, 'fps': 30, 'vbr': 2000, 'filesize': 40_000_000, 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=136'},
            {'format_id': '135', 'ext': 'mp4', 'vcodec': 'avc1.4d401e', 'acodec': 'none', 'width': 854, 'height': 480, 'fps': 30, 'vbr': 800, 'filesize': 16_000_000, 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=135'},
            {'format_id': '18', 'ext': 'mp4', 'vcodec': 'avc1.42001E', 'acodec': 'mp4a.40.2', 'width': 640, 'height': 360, 'fps': 30, 'tbr': 500, 'filesize': 10_000_000, 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=18'},
            {'format_id': '160', 'ext': 'mp4', 'vcodec': 'avc1.4d400c', 'acodec': 'none', 'width': 256, 'height': 144, 'fps': 30, 'vbr': 100, 'filesize': 2_000_000, 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=160'},
        ],
    }
    result = normalize_youtube(sample_info, test_url, 'https://www.youtube.com/watch?v=bze5bt2K6uE')
    assert result['platform'] == 'youtube'
    heights = [v['height'] for v in result['videos']]
    # Highest is 8K (4320), all lower tiers down to 144p are preserved
    assert heights[0] == 4320
    assert {4320, 2160, 1440, 1080, 720, 480, 360, 144}.issubset(set(heights))
    # 8K MP4 pairs with M4A -> mp4; 8K WebM pairs with Opus -> webm; 360p muxed has no audio_url
    av1_8k = next(v for v in result['videos'] if v['gear'] == '571')
    vp9_8k = next(v for v in result['videos'] if v['gear'] == '272')
    muxed_360 = next(v for v in result['videos'] if v['gear'] == '18')
    assert av1_8k['ext'] == 'mp4' and av1_8k['audio_url'].endswith('itag=140') and 'HDR' in av1_8k['item_label']
    assert vp9_8k['ext'] == 'webm' and vp9_8k['audio_url'].endswith('itag=251')
    assert not muxed_360['needs_mux'] and 'audio_url' not in muxed_360
    # Upstream audio_url must not leak through public_result
    pub = public_result(result)
    assert all('audio_url' not in v and 'url' not in v for v in pub['videos'])


def test_youtube_cookie_isolation_and_dual_stream_mux(local, monkeypatch):
    async def scenario():
        observed = []
        WEBM = b'\x1a\x45\xdf\xa3' + b'\x00' * 1024
        def handler(req):
            observed.append((req.url.host, req.headers.get('cookie'), req.headers.get('referer')))
            if 'audio' in str(req.url):
                return httpx.Response(200, content=WEBM)
            return httpx.Response(200, content=WEBM)
        network = Network(httpx.MockTransport(handler), check_dns=False)
        cfg = storage.DEFAULT | {'youtube_cookie': 'SAPISID=yt_secret'}
        for url in ('https://www.youtube.com/watch?v=bze5bt2K6uE', 'https://rr1---sn-a.googlevideo.com/videoplayback?v=1'):
            r = await network.open(url, cfg, media=True)
            await r.aclose()
        assert observed == [
            ('www.youtube.com', 'SAPISID=yt_secret', 'https://www.youtube.com/'),
            ('rr1---sn-a.googlevideo.com', None, 'https://www.youtube.com/'),
        ]

        # Test dual-stream download + mux path using a stubbed muxer
        downloader = Downloads(network)
        monkeypatch.setattr('backend.app.downloader.find_ffmpeg', lambda: 'fake-ffmpeg')
        async def fake_mux(ffmpeg_path, v_part, a_part, out_part, out_ext):
            assert ffmpeg_path == 'fake-ffmpeg' and v_part.is_file() and a_part.is_file()
            out_part.write_bytes(v_part.read_bytes() + a_part.read_bytes())
        monkeypatch.setattr(downloader, '_mux_media', fake_mux)
        result = {'title': 'YouTube 8K', 'source_url': 'https://www.youtube.com/watch?v=bze5bt2K6uE'}
        resource = {
            'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?video=1',
            'audio_url': 'https://rr1---sn-a.googlevideo.com/videoplayback?audio=1',
            'ext': 'webm', 'width': 7680, 'height': 4320, 'label': '8K (WEBM)',
        }
        job = downloader.create(result, resource, 'video', storage.config())
        await asyncio.gather(*list(downloader.tasks.values()))
        assert job['state'] == 'completed'
        assert job['filename'].endswith('.webm')
        assert job['verified_media'] == {'width': 7680, 'height': 4320}
        # Temp .part files must be cleaned up
        dl_dir = local / 'downloads'
        assert not list(dl_dir.glob('*.part'))
        await network.close()
    asyncio.run(scenario())


def test_youtube_native_audio_only_options_and_download(local):
    from backend.app.main import public_result
    from backend.app.youtube import normalize_youtube

    sample_info = {
        'id': 'bze5bt2K6uE',
        'title': 'Audio Demo',
        'uploader': 'Demo Channel',
        'formats': [
            {'format_id': '140', 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'abr': 128, 'filesize': 3_000_000, 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=140'},
            {'format_id': '251', 'ext': 'webm', 'vcodec': 'none', 'acodec': 'opus', 'abr': 160, 'filesize': 3_500_000, 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=251'},
            {'format_id': '137', 'ext': 'mp4', 'vcodec': 'avc1.640028', 'acodec': 'none', 'width': 1920, 'height': 1080, 'fps': 30, 'vbr': 4000, 'filesize': 80_000_000, 'url': 'https://rr1---sn-a.googlevideo.com/videoplayback?itag=137'},
        ],
    }
    result = normalize_youtube(sample_info, 'https://youtu.be/bze5bt2K6uE', 'https://www.youtube.com/watch?v=bze5bt2K6uE')
    assert len(result['audios']) == 2
    assert result['audios'][0]['codec'] == 'Opus' and result['audios'][0]['ext'] == 'webm' and not result['audios'][0]['extract_audio']
    assert result['audios'][1]['codec'] == 'AAC' and result['audios'][1]['ext'] == 'm4a' and not result['audios'][1]['extract_audio']
    pub = public_result(result)
    assert len(pub['audios']) == 2 and all('url' not in a for a in pub['audios'])

    async def scenario():
        M4A = b'\x00\x00\x00\x20ftypM4A ' + b'\x00' * 1024
        network = Network(httpx.MockTransport(lambda req: httpx.Response(200, content=M4A)), check_dns=False)
        downloader = Downloads(network)
        job = downloader.create(result, result['audios'][1], 'audio', storage.config())
        await asyncio.gather(*list(downloader.tasks.values()))
        assert job['state'] == 'completed'
        assert job['filename'].endswith('.m4a')
        assert (local / job['filename']).read_bytes() == M4A
        await network.close()
    asyncio.run(scenario())


def test_video_audio_only_extraction_and_api_parse(local, monkeypatch):
    from backend.app.parser import ensure_audio_options

    async def fake_page(url, cfg, **kwargs):
        return url, page()

    with TestClient(app) as client:
        app.state.network.page = fake_page
        res = client.post('/api/parse', json={'text': SOURCE})
        assert res.status_code == 200
        payload = res.json()
        assert len(payload['audios']) == 1
        audio = payload['audios'][0]
        assert audio['id'] == 'a0' and audio['extract_audio'] is True
        assert '纯音频' in audio['label'] and 'url' not in audio

    # Pure image album must NOT synthesize audio options
    album = normalize({'aweme_id': IDENT, 'images': [{'url_list': ['https://a.douyinpic.com/image.webp']}]}, SOURCE, SOURCE)
    ensure_audio_options(album)
    assert album['audios'] == []

    # Test ffmpeg audio extraction path with stubbed extractor
    async def scenario():
        M4A = b'\x00\x00\x00\x20ftypM4A ' + b'\x00' * 512
        network = Network(httpx.MockTransport(lambda req: httpx.Response(200, content=MP4)), check_dns=False)
        downloader = Downloads(network)
        monkeypatch.setattr('backend.app.downloader.find_ffmpeg', lambda: 'fake-ffmpeg')
        async def fake_extract(ffmpeg_path, video_part, directory, job_id, src_ext, temp_files):
            assert ffmpeg_path == 'fake-ffmpeg' and video_part.is_file() and src_ext == 'mp4'
            out_part = directory / (job_id + '.audio.m4a')
            temp_files.append(out_part)
            out_part.write_bytes(M4A)
            return out_part, 'm4a'
        monkeypatch.setattr(downloader, '_extract_audio', fake_extract)
        result = ensure_audio_options(normalize(item(), SOURCE, SOURCE))
        job = downloader.create(result, result['audios'][0], 'audio', storage.config())
        await asyncio.gather(*list(downloader.tasks.values()))
        assert job['state'] == 'completed'
        assert job['filename'].endswith('.m4a')
        assert (local / job['filename']).read_bytes() == M4A
        assert not list((local / 'downloads').glob('*.part'))
        await network.close()
    asyncio.run(scenario())


def test_douyin_livephoto_note_routes_mp3_to_audios_and_extracts_live_video(local):
    note_item = {
        'aweme_id': IDENT,
        'desc': '实况图集测试',
        'author': {'nickname': '作者'},
        'video': {
            'width': 720, 'height': 720,
            'play_addr': {'url_list': ['https://lf9-music-east.douyinstatic.com/obj/ies-music-hj/123456.mp3']},
        },
        'images': [{
            'width': 2100, 'height': 4096,
            'download_url_list': ['https://p3-pc-sign.douyinpic.com/img1.webp'],
            'video': {
                'width': 720, 'height': 1404,
                'play_addr': {'width': 720, 'height': 1404, 'data_size': 398654, 'url_list': [CDN + '?live=1']},
            },
        }],
        'music': {
            'play_url': {'url_list': ['https://lf9-music-east.douyinstatic.com/obj/ies-music-hj/123456.mp3']},
        },
    }
    result = normalize(note_item, SOURCE, SOURCE)
    assert result['media_type'] == 'mixed'
    assert len(result['images']) == 1
    assert len(result['videos']) == 1 and result['videos'][0]['gear'] == 'livephoto' and result['videos'][0]['url'] == CDN + '?live=1'
    assert len(result['audios']) == 1 and result['audios'][0]['ext'] == 'mp3' and not result['audios'][0]['extract_audio']

    async def scenario():
        MP3 = b'ID3\x04\x00\x00\x00\x00\x00\x00' + b'\x00' * 256
        def handler(req):
            if str(req.url).endswith('.mp3'):
                return httpx.Response(200, content=MP3)
            return httpx.Response(200, content=MP4)
        network = Network(httpx.MockTransport(handler), check_dns=False)
        downloader = Downloads(network)
        job_a = downloader.create(result, result['audios'][0], 'audio', storage.config())
        job_v = downloader.create(result, result['videos'][0], 'video', storage.config())
        await asyncio.gather(*list(downloader.tasks.values()))
        assert job_a['state'] == 'completed' and job_a['filename'].endswith('.mp3')
        assert job_v['state'] == 'completed' and job_v['filename'].endswith('.mp4')
        await network.close()
    asyncio.run(scenario())
