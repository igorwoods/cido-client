import argparse, asyncio, base64, json, re, sys
import aiohttp, websockets
from websockets.exceptions import InvalidStatus

BANNER = r"""
   ____ ___ ____   ___
  / ___|_ _|  _ \ / _ \
 | |    | || | | | | | |
 | |___ | || |_| | |_| |
  \____|___|____/ \___/
  Code-Indexed Domain Organization · tunnel client
"""

async def pump(ws, session, port):
    async for raw in ws:
        msg = json.loads(raw)
        if msg.get('type') != 'request':
            continue
        rid = msg['request_id']
        url = f"http://127.0.0.1:{port}{msg['path']}"
        headers = {k: v for k, v in (msg.get('headers') or {}).items()
                   if k.lower() not in ('host', 'content-length', 'accept-encoding')}
        body = base64.b64decode(msg['body']) if msg.get('body') else None
        try:
            async with session.request(msg['method'], url, headers=headers,
                                       data=body, allow_redirects=False) as r:
                data = await r.read()
                resp = {'type': 'response', 'request_id': rid, 'status': r.status,
                        'headers': dict(r.headers), 'body': base64.b64encode(data).decode()}
        except Exception as e:
            resp = {'type': 'response', 'request_id': rid, 'status': 502,
                    'headers': {'content-type': 'text/plain; charset=utf-8'},
                    'body': base64.b64encode(f'CIDO local error: {e}'.encode()).decode()}
        await ws.send(json.dumps(resp))

async def main():
    ap = argparse.ArgumentParser(description='CIDO reverse tunnel client')
    ap.add_argument('--domain', required=True)
    ap.add_argument('--key', required=True)
    ap.add_argument('--port', type=int, required=True)
    ap.add_argument('--server', default='wss://cido.relaxdev.ru/ws/tunnel')
    a = ap.parse_args()
    print(BANNER)
    if not re.fullmatch(r'[a-z0-9-]+(\.[a-z0-9-]+)*\.[0-9]{2,3}', a.domain):
        sys.exit('❌ --domain: укажите РЕАЛЬНЫЙ домен из панели (например 3644kds.25), а не шаблон «ВАШ.25».')
    if not a.key.startswith('cido_tunnel_') or len(a.key) < 24:
        sys.exit('❌ --key: укажите РЕАЛЬНЫЙ ключ из панели (вкладка «Ключ туннеля»), а не обрезанный шаблон.')
    print(f'   Сервер: {a.server}')
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                async with websockets.connect(a.server, max_size=16 * 1024 * 1024) as ws:
                    await ws.send(json.dumps({'type': 'auth', 'domain': a.domain, 'key': a.key}))
                    hello = json.loads(await ws.recv())
                    if hello.get('type') != 'auth_ok':
                        print('❌ Авторизация отклонена:', hello.get('error'))
                        print('   Проверьте домен и ключ; перевыпустите ключ в панели при сомнении.')
                        return
                    print(f'✅ Туннель установлен: {a.domain} -> 127.0.0.1:{a.port}')
                    print('   Домен помечен «Активен/Онлайн». Ctrl+C для остановки.')
                    await pump(ws, session, a.port)
            except InvalidStatus as e:
                print(f'❌ Сервер отверг WebSocket-рукопожатие: HTTP {e.response.status_code}.')
                print('   1) На RelaxDev задеплоена версия сервера с туннелем? Нажмите «Редеплой» и дождитесь старта.')
                print('   2) Адрес --server верный? По умолчанию wss://cido.relaxdev.ru/ws/tunnel')
                return
            except (websockets.ConnectionClosed, OSError) as e:
                print('⚠️  Обрыв канала:', e, '— переподключение через 3 с…')
                await asyncio.sleep(3)

if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print('\n🔌 Туннель остановлен владельцем.')