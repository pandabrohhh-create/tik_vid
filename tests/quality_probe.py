"""Compare official public playback endpoints for the supplied test work."""
import asyncio
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding='utf-8')
from backend.app.network import Network
from backend.app.storage import config
from backend.app.mp4 import inspect_bytes


async def main():
    network = Network()
    try:
        for host, ratio in [('aweme.snssdk.com', 'original'), ('www.douyin.com', '1080p'), ('www.iesdouyin.com', '1080p')]:
            response = None
            try:
                url = f'https://{host}/aweme/v1/play/?video_id=v2700fgi0000dbra9qnog65hp52btml0&ratio={ratio}&line=0'
                response = await network.open(url, config(), media=True)
                data = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    data.extend(chunk)
                    if len(data) >= 524288:
                        break
                print(json.dumps({'host': host, 'ratio': ratio, 'size': response.headers.get('content-length'),
                    'actual': inspect_bytes(data)}, ensure_ascii=False))
            except Exception as error:
                print(json.dumps({'host': host, 'error': str(error)}, ensure_ascii=False))
            finally:
                if response:
                    await response.aclose()
    finally:
        await network.close()


asyncio.run(main())
