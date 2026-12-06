"""Manual real-network probe; not part of the deterministic test suite."""
import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding='utf-8')
from backend.app.network import Network
from backend.app.parser import Parser
from backend.app.storage import config
from backend.app.downloader import Downloads


async def main():
    args = argparse.ArgumentParser()
    args.add_argument('url', nargs='?', default='https://www.douyin.com/video/6961737553342991651')
    args.add_argument('--download', action='store_true')
    args.add_argument('--width', type=int, help='Download a video with this width')
    args.add_argument('--diagnose', action='store_true')
    options = args.parse_args()
    network = Network()
    try:
        parser = Parser(network)
        if options.diagnose:
            import re
            from backend.app.parser import video_id, hydration
            final, body = await network.page(options.url, config())
            ident = video_id(final)
            print(json.dumps({'stage': 'share', 'final': final, 'id': ident, 'length': len(body),
                'scripts': re.findall(r'<script[^>]*>', body)[:15],
                'has_data': bool(hydration(body, ident)), 'prefix': body[:250]}, ensure_ascii=True))
            if ident:
                for host in ('www.iesdouyin.com', 'www.douyin.com'):
                    for mobile in (False, True):
                        cfg = config()
                        if mobile:
                            cfg['user_agent'] = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1'
                        target = f'https://{host}/share/video/{ident}/' if 'iesdouyin' in host else f'https://{host}/video/{ident}'
                        try:
                            end, text = await network.page(target, cfg)
                            print(json.dumps({'stage': host, 'mobile': mobile, 'length': len(text),
                                'has_data': bool(hydration(text, ident)), 'scripts': re.findall(r'<script[^>]*>', text)[:12],
                                'prefix': text[:250]}, ensure_ascii=True))
                            found = hydration(text, ident)
                            if found:
                                from urllib.parse import urlsplit, parse_qs
                                video = found.get('video') or {}
                                print(json.dumps({'item_keys': list(found), 'video_keys': list(video),
                                    'width': video.get('width'), 'height': video.get('height'),
                                    'addresses': {key: value for key, value in video.items() if key in ('play_addr', 'bit_rate', 'play_addr_h264', 'download_addr')}}, ensure_ascii=True))
                        except Exception as error:
                            print(type(error).__name__)
            return
        started = time.monotonic()
        result, cached = await parser.parse(options.url, config(), refresh=True)
        print(json.dumps({'ok': True, 'elapsed_seconds': round(time.monotonic() - started, 3),
            'title': result['title'], 'extractor': result['extractor'],
            'videos': [{k: v for k, v in r.items() if k not in ('url', 'backup_urls')} for r in result['videos']],
            'image_count': len(result['images'])}, ensure_ascii=False))
        if options.download:
            manager = Downloads(network)
            kind = 'video' if result['videos'] else 'image'
            resource = next((r for r in result['videos'] if r['width'] == options.width), None) if options.width else (result['videos'] or result['images'])[0]
            if resource is None:
                raise ValueError('Requested width was not returned')
            job = manager.create(result, resource, kind, config())
            await asyncio.gather(*list(manager.tasks.values()))
            print(json.dumps(job, ensure_ascii=False))
            if job['state'] == 'completed' and kind == 'video':
                from backend.app.mp4 import inspect_file
                from backend.app import storage
                print(json.dumps({'inspection': inspect_file(storage.ROOT / job['filename'])}, ensure_ascii=False))
            if job['state'] != 'completed':
                raise RuntimeError(job['error'])
    except Exception as error:
        print(json.dumps({'ok': False, 'type': type(error).__name__, 'message': str(error)}, ensure_ascii=False))
        raise SystemExit(1)
    finally:
        await network.close()


asyncio.run(main())
