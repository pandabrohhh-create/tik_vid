import asyncio
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding='utf-8')
from backend.app.network import Network
from backend.app.storage import config
from backend.app.parser import SHARE_USER_AGENT, hydration, normalize


async def main():
    network = Network()
    try:
        ident = '7707529656287397883'
        cfg = config() | {'user_agent': SHARE_USER_AGENT}
        for attempt in range(2):
            final, page = await network.page(f'https://www.iesdouyin.com/share/video/{ident}/', cfg)
            data = hydration(page, ident)
            print(json.dumps({'attempt': attempt, 'final': final, 'length': len(page), 'data': bool(data),
                'cookie_names': [cookie.name for cookie in network.client.cookies.jar]}, ensure_ascii=False))
            if data:
                result = normalize(data, final, final)
                try:
                    response = await network.open(result['videos'][0]['url'], config(), media=True)
                    print(json.dumps({'media_host': response.url.host, 'status': response.status_code,
                        'type': response.headers.get('content-type'), 'size': response.headers.get('content-length')}))
                    await response.aclose()
                except Exception as error:
                    print(str(error))
                break
            await asyncio.sleep(.5)
    finally:
        await network.close()


asyncio.run(main())
