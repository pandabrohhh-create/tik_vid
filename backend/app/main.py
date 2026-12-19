import asyncio
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import storage
from .downloader import Downloads
from .network import Network
from .parser import Parser, ensure_audio_options


@asynccontextmanager
async def lifespan(app):
    app.state.network = Network()
    app.state.parser = Parser(app.state.network)
    app.state.downloads = Downloads(app.state.network)
    app.state.results = {}
    storage.config()
    yield
    await app.state.downloads.close()
    await asyncio.gather(*app.state.parser.pending.values(), return_exceptions=True)
    await app.state.network.close()


app = FastAPI(title='拾影 · 本地媒体下载', lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount('/static', StaticFiles(directory=storage.ROOT / 'frontend'), name='static')


@app.middleware('http')
async def local_only(request: Request, call_next):
    host = urlsplit('http://' + request.headers.get('host', '')).hostname
    origin = request.headers.get('origin')
    if host not in ('127.0.0.1', 'localhost', '::1', 'testserver'):
        return JSONResponse({'detail': '仅接受本机访问'}, status_code=403)
    if origin and origin != str(request.base_url).rstrip('/'):
        return JSONResponse({'detail': '拒绝跨站访问，请直接打开本地界面'}, status_code=403)
    if request.headers.get('sec-fetch-site') == 'cross-site':
        return JSONResponse({'detail': '拒绝跨站访问'}, status_code=403)
    if request.method in ('POST', 'PUT') and request.url.path.startswith('/api/'):
        if request.headers.get('content-type', '').split(';')[0] != 'application/json':
            return JSONResponse({'detail': '需要 JSON 请求'}, status_code=415)
    response = await call_next(request)
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['Content-Security-Policy'] = "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    if request.url.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-store'
    elif request.url.path == '/' or request.url.path.startswith('/static/'):
        response.headers['Cache-Control'] = 'no-cache'
    return response


@app.exception_handler(ValueError)
async def value_error(request, error):
    return JSONResponse({'detail': str(error)}, status_code=400)


@app.exception_handler(httpx.HTTPError)
async def network_error(request, error):
    return JSONResponse({'detail': '平台网络请求失败，请检查网络或稍后重试'}, status_code=502)


class ParseRequest(BaseModel):
    text: str = Field(min_length=1, max_length=10000)
    refresh: bool = False


class DownloadRequest(BaseModel):
    result_id: str = Field(max_length=64)
    resource_id: str = Field(max_length=64)


class Settings(BaseModel):
    download_dir: str = Field(default='downloads', min_length=1, max_length=240)
    cookie: str | None = Field(default=None, max_length=20000)
    weibo_cookie: str | None = Field(default=None, max_length=20000)
    instagram_cookie: str | None = Field(default=None, max_length=20000)
    youtube_cookie: str | None = Field(default=None, max_length=20000)
    user_agent: str = Field(default=storage.DEFAULT['user_agent'], min_length=10, max_length=1000)


def public_result(result):
    public = {k: v for k, v in result.items() if k not in ('videos', 'audios', 'images', 'cover_url')}
    for kind in ('videos', 'audios', 'images'):
        public[kind] = [{k: v for k, v in resource.items()
                         if k not in ('url', 'backup_urls', 'preview_url', 'audio_url', 'audio_backup_urls')}
                        for resource in (result.get(kind) or [])]
    public['has_cover'] = bool(result.get('cover_url'))
    return public


@app.get('/')
async def index():
    return FileResponse(storage.ROOT / 'frontend' / 'index.html')


@app.get('/api/health')
async def health():
    return {'ok': True, 'version': '1.0.0'}


@app.post('/api/parse')
async def parse(req: ParseRequest):
    start = time.monotonic()
    result, cached = await app.state.parser.parse(req.text, storage.config(), req.refresh)
    result['id'] = secrets.token_hex(16)
    result['expires_at'] = time.monotonic() + 600
    for index, resource in enumerate(result['videos']):
        resource['id'] = f'v{index}'
        dimensions = f"{resource['width']} × {resource['height']}" if resource['width'] and resource['height'] else '分辨率未知'
        item_label = resource.get('item_label') or ''
        label = (item_label if item_label
                 else '超高清 HD' if resource.get('gear') == 'source_candidate' and index == 0
                 else '平台标注原画' if resource['platform_original'] else '视频')
        is_multi_clip = resource.get('gear') == 'livephoto' or item_label.startswith(('轮播视频', '视频 '))
        resource['label'] = f'{label} · {dimensions}' + (' · 最佳可用' if index == 0 and not is_multi_clip else '')
        if resource.get('size_bytes'):
            resource['label'] += f" · {resource['size_bytes'] / 1048576:.2f} MB"
        if resource['width'] and resource['height']:
            resource['label'] += ' · ' + ('文件实测' if resource.get('dimensions_verified') else '平台标称')
    ensure_audio_options(result)
    for index, resource in enumerate(result['audios']):
        resource['id'] = f'a{index}'
        ext_tag = (resource.get('ext') or 'm4a').upper()
        item_label = resource.get('item_label') or f'纯音频 ({ext_tag})'
        parts = [item_label]
        if resource.get('codec') and resource['codec'] != '未知':
            parts.append(resource['codec'])
        if resource.get('bitrate'):
            parts.append(f"{round(resource['bitrate'] / 1000)} kbps")
        if index == 0 and not resource.get('multi_clip'):
            parts.append('推荐')
        if resource.get('size_bytes'):
            parts.append(f"{resource['size_bytes'] / 1048576:.2f} MB")
        resource['label'] = ' · '.join(parts)
    for index, resource in enumerate(result['images']):
        resource['id'] = f'i{index}'
        resource['label'] = f'图片 {index + 1}'
    # The result registry is time-limited and bounded; clients cannot submit arbitrary URLs.
    for ident, old in list(app.state.results.items()):
        if old['expires_at'] < time.monotonic():
            app.state.results.pop(ident)
    while len(app.state.results) >= 128:
        app.state.results.pop(next(iter(app.state.results)))
    app.state.results[result['id']] = result
    public = public_result(result)
    public.pop('expires_at', None)
    return {**public, 'cache_hit': cached, 'elapsed_ms': round((time.monotonic() - start) * 1000)}


def get_result(ident):
    result = app.state.results.get(ident)
    if not result or result['expires_at'] < time.monotonic():
        raise HTTPException(410, '解析结果已过期，请重新解析')
    return result


@app.post('/api/download')
async def download(req: DownloadRequest):
    result = get_result(req.result_id)
    for kind, media_kind in (('videos', 'video'), ('audios', 'audio'), ('images', 'image')):
        for resource in (result.get(kind) or []):
            if resource['id'] == req.resource_id:
                return app.state.downloads.create(result, resource, media_kind, storage.config())
    raise HTTPException(404, '未找到媒体档位')


@app.get('/api/jobs')
async def jobs():
    return {'items': list(reversed(list(app.state.downloads.jobs.values())))}


@app.post('/api/jobs/{ident}/cancel')
async def cancel(ident: str):
    app.state.downloads.cancel(ident)
    return {'ok': True}


@app.get('/api/history')
async def history():
    return {'items': storage.history()}


@app.get('/api/files/{ident}')
async def file(ident: str):
    items = [*app.state.downloads.jobs.values(), *storage.history()]
    item = next((item for item in items if item['id'] == ident and item['state'] == 'completed'), None)
    if not item:
        raise HTTPException(404, '未找到已完成文件')
    path = (storage.ROOT / item['filename']).resolve()
    if not path.is_relative_to(storage.ROOT) or not path.is_file():
        raise HTTPException(404, '文件已移动或删除')
    return FileResponse(path, filename=path.name)


@app.get('/api/cover/{ident}')
async def cover(ident: str):
    result = get_result(ident)
    if not result.get('cover_url'):
        raise HTTPException(404)
    return await image_response(result['cover_url'])


@app.get('/api/preview/{ident}/{resource_id}')
async def preview(ident: str, resource_id: str):
    result = get_result(ident)
    resource = next((image for image in result['images'] if image['id'] == resource_id), None)
    if resource is None:
        raise HTTPException(404, '未找到图片')
    return await image_response(resource.get('preview_url') or resource['url'])


async def image_response(url):
    from fastapi.responses import Response
    response = await app.state.network.open(url, storage.config(), media=True)
    try:
        data = bytearray()
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > 20 * 1024 * 1024:
                raise HTTPException(413)
        from .downloader import media_extension
        ext = media_extension(data[:32], 'image')
        return Response(bytes(data), media_type={'jpg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp',
            'gif': 'image/gif', 'avif': 'image/avif', 'heic': 'image/heic'}[ext])
    finally:
        await response.aclose()


@app.get('/api/settings')
async def settings():
    cfg = storage.config()
    return {'download_dir': cfg['download_dir'], 'resolved_download_dir': cfg['resolved_download_dir'],
            'user_agent': cfg['user_agent'], 'has_cookie': bool(cfg['cookie']),
            'has_weibo_cookie': bool(cfg.get('weibo_cookie')),
            'has_instagram_cookie': bool(cfg.get('instagram_cookie')),
            'has_youtube_cookie': bool(cfg.get('youtube_cookie'))}


@app.put('/api/settings')
async def update_settings(req: Settings):
    values = req.model_dump(exclude_none=True)
    if values.get('instagram_cookie'):
        raw_ig = values['instagram_cookie'].strip()
        if raw_ig and '=' not in raw_ig and ';' not in raw_ig:
            values['instagram_cookie'] = f'sessionid={raw_ig}'
    for key in ('cookie', 'weibo_cookie', 'instagram_cookie', 'user_agent'):
        if '\r' in values.get(key, '') or '\n' in values.get(key, ''):
            raise ValueError('Cookie 和 User-Agent 不可包含换行')
        try:
            values.get(key, '').encode('ascii')
        except UnicodeEncodeError:
            raise ValueError('Cookie 和 User-Agent 必须为浏览器请求头中的 ASCII 内容') from None
    if 'youtube_cookie' in values:
        try:
            values['youtube_cookie'].encode('ascii')
        except UnicodeEncodeError:
            raise ValueError('YouTube Cookie 必须为 ASCII 内容（支持请求头 Cookie 或 Netscape cookies.txt）') from None
    storage.save_config(values)
    app.state.parser.clear()
    app.state.results.clear()
    return await settings()
