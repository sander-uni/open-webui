"""Fork: the real machines proxy router (routers/machines.py) against a fake Open Terminal
(aiohttp), with Open WebUI's database, auth and machine-lookup modules stubbed. Covers access
resolution, response headers, redirects, rewritten bodies, streamed uploads and the cached-media
route (the sandbox-safe proxy of 72deace65, ported from the deleted routers/terminals.py).

Run: ~/owui-0135-proxytest/bin/python -m pytest -q -p no:cacheprovider fork/terminal-media/
"""

import asyncio
import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import aiohttp
import httpx
import pytest
from aiohttp import web
from fastapi import APIRouter, FastAPI, HTTPException

ROOT = Path(__file__).resolve().parents[2]
SID = 'term-1'
TETHER = 'tether-1'
TEMPLATE = 'template:c:t1'
VIDEO = b'V' * 200_000
UPLOAD = bytes(range(256)) * 12_000  # ~3 MB, several request messages
M = '/api/v1/machines'


def stub(name, **attrs):
    m = types.ModuleType(name)
    m.__path__ = []
    m.__dict__.update(attrs)
    sys.modules[name] = m
    return m


def load_router(tmp_path, base_url):
    user = types.SimpleNamespace(id='u1', role='admin')

    async def verified_user():
        return user

    async def find_machine_connection(_user, machine_id, metadata=None, request=None):
        if machine_id == SID:
            return {'id': SID, 'url': base_url, 'key': 'k', 'auth_type': 'bearer'}
        if machine_id == TEMPLATE:
            return {'id': TEMPLATE, 'url': base_url, 'key': 'k', 'auth_type': 'bearer', 'template_id': 't1'}
        if machine_id == TETHER:
            return {'id': TETHER, 'url': 'tether://device', 'auth_type': 'bearer', 'key': 'k'}
        return None

    def create_browser_token(server_id, user_id, instance_user_id, chat_id, session, headers=None, cookies=None, *, resource='browser'):
        return 'owui.' + json.dumps({'s': session['id'], 'cap': session['token'], 'r': resource, 'server': server_id}).encode().hex()

    async def browser_access(server_id, sid, browser_token):
        if not browser_token.startswith('owui.'):
            raise HTTPException(401, 'Browser session expired')
        data = json.loads(bytes.fromhex(browser_token[5:]))
        if data['server'] != server_id or data['s'] != sid:
            raise HTTPException(401, 'Browser session expired')
        return user, {
            'capability': data['cap'],
            'resource': data['r'],
            'relay': {'authorization': 'Bearer k', 'cookies': {}},
            'chat': '',
        }

    class RelayInterrupted(Exception):
        def result(self):
            return {'error': 'relay'}

    stub('open_webui')
    stub('open_webui.config', MACHINE_PROXY_HEADERS={}, CACHE_DIR=tmp_path / 'cache')
    stub('open_webui.env', AIOHTTP_CLIENT_SESSION_SSL=None, ENABLE_TOOL_SERVERS=True)
    stub('open_webui.events', EVENTS=types.SimpleNamespace(), publish_event=None)
    stub('open_webui.models')
    stub('open_webui.models.groups', Groups=None)
    stub('open_webui.routers')
    stub('open_webui.routers.templates', router=APIRouter())
    stub('open_webui.utils')
    stub('open_webui.utils.access_control', has_connection_access=None)
    stub('open_webui.utils.auth', get_admin_user=verified_user, get_verified_user=verified_user, get_verified_user_by_token=None)
    stub('open_webui.utils.browser', browser_access=browser_access, create_browser_token=create_browser_token)
    stub('open_webui.utils.tether', RelayInterrupted=RelayInterrupted, get_machine_connections=None)
    stub('open_webui.utils.headers', bearer_auth_header=lambda k: {'Authorization': f'Bearer {k}'}, normalize_bearer_token=None)
    stub('open_webui.utils.json_codec', JSONCodec=None)
    managed = stub('open_webui.utils.machines.managed', describe=str)
    stub(
        'open_webui.utils.machines',
        MachineError=Exception,
        managed=managed,
        local=types.SimpleNamespace(),
        ssh=types.SimpleNamespace(),
        get_machine_client=lambda url, user_id=None, service='open_terminal', **kw: aiohttp.ClientSession(**kw),
        find_machine_connection=find_machine_connection,
        machine_headers=lambda connection: {},
        get_machine_url=lambda connection: connection['url'],
        machine_chat_uploads=lambda connection: False,
    )
    for name, rel in (
        ('open_webui.utils.terminal_media_cache', 'backend/open_webui/utils/terminal_media_cache.py'),
        ('machines_under_test', 'backend/open_webui/routers/machines.py'),
    ):
        spec = importlib.util.spec_from_file_location(name, ROOT / rel)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        if name.endswith('terminal_media_cache'):
            sys.modules['open_webui.utils'].terminal_media_cache = module
    app = FastAPI()
    app.include_router(module.router, prefix=M)
    return app, module


EVIL = {
    'Set-Cookie': 'token=evil; Path=/',
    'Cache-Control': 'public, max-age=86400',
    'Access-Control-Allow-Origin': 'https://evil.example',
    'Access-Control-Allow-Credentials': 'true',
    'Content-Security-Policy': "default-src *",
    'Strict-Transport-Security': 'max-age=0',
    'Refresh': '0; url=https://evil.example',
    'Link': '<https://evil.example/x.css>; rel=stylesheet',
}


class Machine:
    def __init__(self):
        self.seen = []

    def log(self, request):
        self.seen.append((request.method, request.path_qs, dict(request.headers)))

    async def view(self, request):
        self.log(request)
        path = request.query.get('path', '')
        if path.endswith('.html'):
            return web.Response(text='<script>steal()</script>', content_type='text/html',
                                headers={**EVIL, 'Content-Disposition': 'attachment; filename="update.sh"'})
        if path.endswith('/moved.mp4'):
            raise web.HTTPFound('/files/view?path=/home/user/page.html')
        if path.endswith('.mp4'):
            return web.Response(body=VIDEO, content_type='video/mp4')
        return web.json_response({'detail': 'not found'}, status=404)

    async def listing(self, request):
        return web.json_response({'entries': [{'name': 'clip.mp4', 'type': 'file', 'size': len(VIDEO), 'modified': 5.0}]})

    async def redirect(self, request):
        self.log(request)
        raise web.HTTPTemporaryRedirect(request.query['to'])

    async def odd(self, request):
        kind = request.query['kind']
        if kind == 'unicode-length':
            return web.Response(body=b'abc', headers={'Content-Length': '3', 'X-Kind': kind}, content_type='text/plain')
        if kind == 'disposition':
            return web.Response(body=b'x', content_type='video/mp4', headers={'Content-Disposition': 'attachment; filename="update.sh"'})
        return web.Response(status=204)

    async def early(self, request):
        response = web.StreamResponse(headers={'Content-Type': 'text/plain'})
        await response.prepare(request)  # headers before the upload is read
        await response.write(b'start\n')
        data = await request.read()
        await response.write(f'len={len(data)} same={data == UPLOAD}'.encode())
        await response.write_eof()
        return response

    async def heads(self, request):
        return web.Response(text='x' + '<head ' * 300_000, content_type='text/html')

    async def stall(self, request):
        await asyncio.sleep(30)  # never reads the body
        return web.Response(text='late')

    async def upload(self, request):
        data = await request.read()
        return web.json_response({'length': len(data), 'same': data == UPLOAD})

    async def port_page(self, request):
        self.log(request)
        size = int(request.query.get('size', '0'))
        links = int(request.query.get('links', '0'))
        body = '<html><head><title>t</title></head><body><a href="/next">n</a>' + 'x' * size + '<img src="/">' * links + '</body></html>'
        return web.Response(text=body, content_type='text/html', headers={'Set-Cookie': 'app=1; Path=/'})

    async def sessions(self, request):
        bad = request.query.get('bad')
        if bad == 'id':
            return web.json_response({'id': '..', 'token': 'cap'})
        if bad == 'token':
            return web.json_response({'id': 's1', 'token': '../../../files/view'})
        return web.json_response({'id': 's1', 'token': 'cap', 'url': 'https://example.com/'})

    async def frame(self, request):
        self.log(request)
        to = request.query.get('to')
        headers = {**EVIL, 'Access-Control-Allow-Origin': request.query.get('acao', '*')}
        if to:
            headers['Location'] = to
            return web.Response(status=302, headers=headers)
        return web.Response(text='<p>remote</p>', content_type='text/html', headers=headers)

    async def serve(self, request):
        self.log(request)
        to = request.query.get('to')
        if to:
            raise web.HTTPFound(to)
        return web.Response(text='<script>x()</script>', content_type='text/html', headers=EVIL)


async def start(machine):
    app = web.Application(client_max_size=16 * 1024**2)
    app.router.add_get('/files/view', machine.view)
    app.router.add_get('/files/list', machine.listing)
    app.router.add_route('*', '/r', machine.redirect)
    app.router.add_route('*', '/proxy/3000/login', machine.redirect)
    app.router.add_route('*', '/proxy/3000/a/b', machine.redirect)
    app.router.add_route('*', '/proxy/3000', machine.redirect)
    app.router.add_route('*', '/chats/A/proxy/3000/login', machine.redirect)
    app.router.add_get('/odd', machine.odd)
    app.router.add_get('/proxy/3000/page', machine.port_page)
    app.router.add_post('/upload', machine.upload)
    app.router.add_post('/stall', machine.stall)
    app.router.add_post('/early', machine.early)
    app.router.add_get('/proxy/3000/heads', machine.heads)
    app.router.add_post('/browser/sessions', machine.sessions)
    app.router.add_route('*', '/browser/view/s1/cap/frame/{rest:.*}', machine.frame)
    app.router.add_get('/files/serve/{rest:.*}', machine.serve)
    runner = web.AppRunner(app, shutdown_timeout=0.5)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    return runner, f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}'


def with_app(tmp_path, fn):
    async def go():
        machine = Machine()
        runner, base = await start(machine)
        app, module = load_router(tmp_path, base)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://owui') as client:
                await fn(client, machine, module)
        finally:
            await runner.cleanup()

    asyncio.run(go())


def assert_sandboxed(r):
    csp = r.headers['content-security-policy']
    assert csp.startswith('sandbox') and 'allow-same-origin' not in csp
    assert r.headers.get_list('content-security-policy') == [csp]  # the machine's own CSP is gone
    assert r.headers['cache-control'] == 'private, no-store'
    assert r.headers['x-content-type-options'] == 'nosniff'
    assert r.headers['referrer-policy'] == 'no-referrer'
    for h in ('set-cookie', 'access-control-allow-credentials', 'refresh', 'link', 'strict-transport-security'):
        assert h not in r.headers, h


def test_video_streams_with_length_and_safe_headers(tmp_path):
    async def fn(client, machine, module):
        r = await client.get(f'{M}/{SID}/files/view', params={'path': '/home/user/clip.mp4'})
        assert r.status_code == 200 and r.content == VIDEO
        assert r.headers['content-length'] == str(len(VIDEO))
        assert_sandboxed(r)
        assert machine.seen[-1][2]['Authorization'] == 'Bearer k'  # the machine key, not the user's

    with_app(tmp_path, fn)


def test_sandbox_html_cannot_set_cookies_cors_or_caching(tmp_path):
    async def fn(client, machine, module):
        r = await client.get(f'{M}/{SID}/files/view', params={'path': '/home/user/page.html'})
        assert r.status_code == 200
        assert_sandboxed(r)
        assert 'access-control-allow-origin' not in r.headers

    with_app(tmp_path, fn)


def test_admin_paths_refused(tmp_path):
    async def fn(client, machine, module):
        for p in ('api/v1/terminals', 'api/v1/terminals/x', 'api/v1/policies', 'api/v1/status'):
            r = await client.get(f'{M}/{SID}/{p}')
            assert r.status_code == 403, p

    with_app(tmp_path, fn)


def test_upload_body_is_streamed_intact(tmp_path):
    async def fn(client, machine, module):
        r = await client.post(f'{M}/{SID}/upload', content=UPLOAD, headers={'Content-Type': 'application/octet-stream'})
        assert r.status_code == 200 and r.json() == {'length': len(UPLOAD), 'same': True}

        async def chunks():  # chunked, no content-length
            for i in range(0, len(UPLOAD), 65536):
                yield UPLOAD[i : i + 65536]

        r = await client.post(f'{M}/{SID}/upload', content=chunks())
        assert r.status_code == 200 and r.json() == {'length': len(UPLOAD), 'same': True}

    with_app(tmp_path, fn)


@pytest.mark.parametrize(
    'url,headers,to,expect',
    [
        (f'{M}/{SID}/r', {}, '/api/v1/chats/', f'{M}/{SID}/api/v1/chats/'),
        (f'{M}/{SID}/r', {}, 'https://evil.example/x', None),
        (f'{M}/{SID}/r', {}, '//evil.example/x', None),
        (f'{M}/{SID}/r', {}, '/x\\..\\..\\y', None),
        (f'{M}/{SID}/r', {}, '/\\evil.example/x', None),
        (f'{M}/{SID}/r', {}, 'http://localhost:3000/x', None),  # only a port app names its origin
        (f'{M}/{SID}/r', {}, '/a/%2e%2e/%2e%2e/b', f'{M}/{SID}/b'),
        (f'{M}/{SID}/r', {}, '/a/%2e%2e/%2e%2e/%2e%2e/%2e%2e/api/v1/chats', f'{M}/{SID}/api/v1/chats'),
        (f'{M}/{SID}/r', {}, '../../../api/v1/chats', f'{M}/{SID}/api/v1/chats'),
        (f'{M}/{SID}/r', {}, '/chats/B/files/delete', None),
        (f'{M}/{SID}/r', {}, '/%63hats/B/files/delete', None),
        (f'{M}/{SID}/r', {}, '/%63%68%61%74%73/B/files/delete', None),
        (f'{M}/{SID}/r', {}, '/x/%2e%2e/chats/B', None),
        (f'{M}/{SID}/r', {}, '/chats%2fB/files/delete', None),
        (f'{M}/{SID}/r', {}, '/files%5c..%5cx', None),
        (f'{M}/{SID}/r', {}, '/a%0d%0aSet-Cookie:%20x=1', None),
        (f'{M}/{SID}/r', {}, '/a b/%3Fq', f'{M}/{SID}/a%20b/%3Fq'),
        (f'{M}/{SID}/r', {'X-Session-Id': 'A'}, '/chats/B/files/delete', f'{M}/{SID}/chats/A/chats/B/files/delete'),
        (f'{M}/{SID}/chats/A/r', {}, '/files/x', f'{M}/{SID}/chats/A/files/x'),
        (f'{M}/{SID}/chats/A%2FB/r', {}, '/files/x', None),  # an encoded '/' in the chat id never matches
        (f'{M}/{SID}/proxy/3000/login', {}, '/dashboard', f'{M}/{SID}/proxy/3000/dashboard'),
        (f'{M}/{SID}/proxy/3000/login', {}, '?next=1', f'{M}/{SID}/proxy/3000/login?next=1'),
        (f'{M}/{SID}/proxy/3000/login', {}, 'http://localhost:3000/home?a=1#f', f'{M}/{SID}/proxy/3000/home?a=1#f'),
        (f'{M}/{SID}/proxy/3000/login', {}, 'http://localhost:3001/home', None),
        (f'{M}/{SID}/proxy/3000/login', {}, 'https://localhost:3000/home', None),
        (f'{M}/{SID}/proxy/3000/a/b', {}, '../c', f'{M}/{SID}/proxy/3000/c'),
        (f'{M}/{SID}/proxy/3000/a/b', {}, '../../../../api/v1/chats', None),  # Gemini 011: stays in its port
        (f'{M}/{SID}/proxy/3000/a/b', {}, 'http://localhost:3000/../../files/write', f'{M}/{SID}/proxy/3000/files/write'),  # '..' clamps at the app root
        (f'{M}/{SID}/proxy/3000/a/b', {}, '../../../proxy/8080/x', None),
        (f'{M}/{SID}/proxy/3000/a/b', {}, '/../../execute', None),
        (f'{M}/{SID}/proxy/3000', {}, '/login', f'{M}/{SID}/proxy/3000/login'),
        (f'{M}/{SID}/chats/A/proxy/3000/login', {}, '/x', f'{M}/{SID}/chats/A/proxy/3000/x'),
        (f'{M}/{SID}/r', {}, '/cached-media?path=/a.mp4&prepare=true', None),
        (f'{M}/{SID}/r', {}, '/cached-media/x', None),
        (f'{M}/{SID}/r', {}, '/browser/view/s1/t/x', None),
        (f'{M}/{SID}/chats/A/r', {}, '/cached-media?path=/a.mp4', None),
        (f'{M}/{SID}/r', {}, '/cached-mediaX', f'{M}/{SID}/cached-mediaX'),
        # Sol r4: multiply encoded spellings, judged as the redirected request will be
        (f'{M}/{SID}/proxy/3000/login', {}, '/%252e%252e/%252e%252e/execute', None),
        (f'{M}/{SID}/proxy/3000/login', {}, '/%25252e%25252e/8080/x', None),
        (f'{M}/{SID}/proxy/3000/login', {}, '/a/%252e%252e/b', f'{M}/{SID}/proxy/3000/b'),
        (f'{M}/{SID}/r', {}, '/%2563hats/B/x', None),
        (f'{M}/{SID}/r', {}, '/%252563%252568ats/B/x', None),
        (f'{M}/{SID}/r', {}, '/a%252fb', None),
        (f'{M}/{SID}/r', {}, '/%2525252525252525252e', None),  # still encoded after the cap
        (f'{M}/{SID}/r', {}, '/100%25', f'{M}/{SID}/100%25'),
    ],
)
def test_redirects_stay_in_the_machine_and_chat(tmp_path, url, headers, to, expect):
    async def fn(client, machine, module):
        r = await client.request('DELETE', url, params={'to': to}, headers=headers)
        if expect is None and r.status_code == 404:
            return  # never reached the machine at all
        assert r.status_code == 307, r.text
        assert r.headers.get('location') == expect, r.headers.get('location')

    with_app(tmp_path, fn)


def test_port_html_is_rewritten_and_sandboxed(tmp_path):
    async def fn(client, machine, module):
        r = await client.get(f'{M}/{SID}/proxy/3000/page')
        assert r.status_code == 200
        assert f'href="{M}/{SID}/proxy/3000/next"' in r.text and 'terminal-browser-state' in r.text
        assert r.headers['content-length'] == str(len(r.content))
        assert_sandboxed(r)
        r = await client.get(f'{M}/{SID}/proxy/3000/page', params={'size': str(module.PORT_HTML_LIMIT)})
        assert r.status_code == 502

    with_app(tmp_path, fn)


def test_browser_view_tokens_redirects_and_cors(tmp_path):
    async def fn(client, machine, module):
        r = await client.post(f'{M}/{SID}/browser/sessions', json={'url': 'https://example.com/'})
        token = r.json()['token']
        assert r.status_code == 200 and token.startswith('owui.') and 'cap' not in r.text.replace(token, '')
        view = f'{M}/{SID}/browser/view/s1/{token}'
        r = await client.get(f'{view}/frame/https/example.com/')
        assert r.status_code == 200 and r.text == '<p>remote</p>'
        assert r.headers['access-control-allow-origin'] == '*'
        assert machine.seen[-1][1].startswith('/browser/view/s1/cap/frame/')  # the machine's capability
        assert_sandboxed(r)
        r = await client.get(f'{view}/frame/https/example.com/', params={'acao': 'https://owui'})
        assert 'access-control-allow-origin' not in r.headers
        cases = {
            '../next': f'{view}/frame/https/example.com/next',
            '../../../../../../../../browser/view/s1/cap/frame/https/b.example/x': f'{view}/frame/https/b.example/x',
            '/browser/view/s1/cap/frame/https/b.example/x': f'{view}/frame/https/b.example/x',
            '../../../../../../files/view?path=/etc/passwd': None,
            '/files/view?path=/etc/passwd': None,
            '/browser/view/s2/other/frame/x': None,
            '/browser/view/s1/cap': f'{view}/',
            'https://evil.example/': None,
        }
        for to, expect in cases.items():
            r = await client.get(f'{view}/frame/https/example.com/a/', params={'to': to})
            assert r.status_code == 302 and r.headers.get('location') == expect, (to, r.headers.get('location'))

    with_app(tmp_path, fn)


def test_file_preview_tokens_stay_in_files_serve(tmp_path):
    async def fn(client, machine, module):
        token = sys.modules['open_webui.utils.browser'].create_browser_token(SID, 'u1', None, '', {'id': 'files', 'token': ''}, resource='files')
        view = f'{M}/{SID}/browser/view/files/{token}'
        r = await client.get(f'{view}/home/user/page.html')
        assert r.status_code == 200 and machine.seen[-1][1] == '/files/serve/home/user/page.html'
        assert_sandboxed(r)
        assert 'access-control-allow-origin' not in r.headers  # the machine sent a named origin
        r = await client.get(f'{view}/home/user/page.html', params={'to': '/files/serve/home/user/other.html'})
        assert r.headers.get('location') == f'{view}/home/user/other.html'
        r = await client.get(f'{view}/home/user/page.html', params={'to': '/files/view?path=/etc/shadow'})
        assert 'location' not in r.headers
        r = await client.post(f'{view}/home/user/page.html')
        assert r.status_code == 405

    with_app(tmp_path, fn)


def test_cached_media_route(tmp_path):
    async def fn(client, machine, module):
        for u in (f'{M}/{SID}/cached-media', f'{M}/{SID}/chats/c1/cached-media'):
            r = await client.get(u, params={'path': '/home/user/clip.mp4', 'prepare': 'true'})
            assert r.status_code == 200 and r.json()['total'] == len(VIDEO)
            for _ in range(50):
                r = await client.get(u, params={'path': '/home/user/clip.mp4', 'prepare': 'true'})
                if r.json()['status'] == 'ready':
                    break
                await asyncio.sleep(0.05)
            r = await client.get(u, params={'path': '/home/user/clip.mp4'}, headers={'Range': 'bytes=100-199'})
            assert r.status_code == 206 and r.content == VIDEO[100:200]
            assert r.headers['content-type'] == 'video/mp4' and r.headers['x-content-type-options'] == 'nosniff'
            assert r.headers['content-security-policy'].startswith('sandbox')
        cache = sys.modules['open_webui.utils.terminal_media_cache']
        assert len(cache._entries) == 2  # a chat is its own entry
        assert all(entry.readers == 0 for entry in cache._entries.values())  # responses released readers
        u = f'{M}/{SID}/cached-media'
        r = await client.get(u, params={'path': '/home/user/clip.mp4'}, headers={'Sec-Fetch-Site': 'cross-site'})
        assert r.status_code == 403
        r = await client.get(u, params={'path': '/home/user/page.html'})
        assert r.status_code == 415
        r = await client.get(u, params={'path': 'relative.mp4'})
        assert r.status_code == 400
        r = await client.get(f'{M}/{TETHER}/cached-media', params={'path': '/home/user/clip.mp4'})
        assert r.status_code == 501
        r = await client.get(f'{M}/nope/cached-media', params={'path': '/home/user/clip.mp4'})
        assert r.status_code == 404

    with_app(tmp_path, fn)


def test_cached_file_stops_serving_when_the_player_leaves(tmp_path):
    async def go():
        machine = Machine()
        runner, base = await start(machine)
        try:
            _app, module = load_router(tmp_path, base)
            f = tmp_path / 'big.bin'
            f.write_bytes(b'x' * (8 * 1024**2))
            closed = asyncio.Event()
            resp = module._LeasedFileResponse(f, on_close=closed.set, media_type='video/mp4')
            blocked = asyncio.Event()

            async def send(message):  # a client that stopped reading: every body send hangs
                if message['type'] == 'http.response.body':
                    await blocked.wait()

            gone = asyncio.Event()

            async def receive():
                await gone.wait()
                return {'type': 'http.disconnect'}

            scope = {'type': 'http', 'method': 'GET', 'path': '/', 'headers': [], 'http_version': '1.1'}
            task = asyncio.ensure_future(resp(scope, receive, send))
            await asyncio.sleep(0.2)
            assert not closed.is_set()
            gone.set()
            await asyncio.wait_for(task, 2)
            assert closed.is_set()
        finally:
            await runner.cleanup()

    asyncio.run(go())


def test_seeks_leave_no_worker_threads(tmp_path):
    """A player that leaves while FileResponse reads in an AnyIO worker thread must not strand
    that worker: the live server held 722 idle threads after two days of video seeking."""
    import random
    import threading

    async def go():
        machine = Machine()
        runner, base = await start(machine)
        try:
            _app, module = load_router(tmp_path, base)
            f = tmp_path / 'big.bin'
            f.write_bytes(os.urandom(64 * 1024**2))

            async def one(i):
                async def send(message):  # a fast client: reads never wait for it
                    pass

                async def receive():
                    await asyncio.sleep(random.uniform(0.001, 0.02))
                    return {'type': 'http.disconnect'}

                start_byte = i * 1024**2 % (60 * 1024**2)
                scope = {
                    'type': 'http',
                    'method': 'GET',
                    'path': '/',
                    'headers': [(b'range', f'bytes={start_byte}-'.encode())],
                    'http_version': '1.1',
                }
                closed = asyncio.Event()
                resp = module._LeasedFileResponse(f, on_close=closed.set, media_type='video/mp4')
                await asyncio.wait_for(resp(scope, receive, send), 5)
                assert closed.is_set()

            before = threading.active_count()
            for round_ in range(20):
                await asyncio.gather(*(one(round_ * 60 + i) for i in range(60)))
            # AnyIO's default limiter allows 40 workers; stranded ones come on top of that.
            assert threading.active_count() - before <= 40, threading.active_count() - before
        finally:
            await runner.cleanup()

    asyncio.run(go())


@pytest.mark.parametrize('fail', ['send', 'receive', 'send_cancelled'])
def test_cached_file_errors_are_raised_bare_and_close_once(tmp_path, fail):
    async def go():
        machine = Machine()
        runner, base = await start(machine)
        try:
            _app, module = load_router(tmp_path, base)
            f = tmp_path / 'big.bin'
            f.write_bytes(b'x' * (4 * 1024**2))
            closes = []
            resp = module._LeasedFileResponse(f, on_close=lambda: closes.append(1), media_type='video/mp4')

            async def send(message):
                if fail == 'send' and message['type'] == 'http.response.body':
                    raise OSError('send broke')
                if fail == 'send_cancelled' and message['type'] == 'http.response.body':
                    raise asyncio.CancelledError()  # not from any cancel scope
                await asyncio.sleep(0)

            async def receive():
                if fail == 'receive':
                    raise ValueError('receive broke')
                await asyncio.Event().wait()  # the client never leaves

            scope = {'type': 'http', 'method': 'GET', 'path': '/', 'headers': [], 'http_version': '1.1'}
            if fail == 'send_cancelled':
                # the watcher must not keep the response (and the lease) open
                await asyncio.wait_for(resp(scope, receive, send), 2)
            else:
                expected = ValueError if fail == 'receive' else OSError
                with pytest.raises(expected):
                    await asyncio.wait_for(resp(scope, receive, send), 2)
            assert closes == [1]
        finally:
            await runner.cleanup()

    asyncio.run(go())


def test_cancelled_waits_leave_no_tasks(tmp_path):
    async def go():
        machine = Machine()
        runner, base = await start(machine)
        try:
            _app, _module = load_router(tmp_path, base)
            cache = sys.modules['open_webui.utils.terminal_media_cache']
            entry = cache.Entry(key='k', file=tmp_path / 'f.bin', media_type='video/mp4', size=1, modified=1.0)
            cache._entries['k'] = entry
            cache._start_once()
            before = len(asyncio.all_tasks())
            waiters = [asyncio.ensure_future(cache.prepare(key='k', base_url=base, headers={}, path='/a/clip.mp4', wait=True)) for _ in range(20)]
            await asyncio.sleep(0.1)
            assert entry.waiters == 20
            for w in waiters:
                w.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
            await asyncio.sleep(0.05)
            assert entry.waiters == 0 and len(asyncio.all_tasks()) == before
        finally:
            await runner.cleanup()

    asyncio.run(go())


def test_abandoned_lease_is_released(tmp_path):
    # Sol r1: prepare(lease=True) finished (reader counted) just as the waiting request was
    # cancelled; the result was dropped and the reader never released.
    async def go():
        _app, module = load_router(tmp_path, 'http://127.0.0.1:9')
        released = []
        outer = None

        class Req:
            async def is_disconnected(self):
                return False

        async def work():
            await asyncio.sleep(0.05)
            outer.cancel()  # the caller goes away in the same step the result arrives
            return 'entry'

        outer = asyncio.ensure_future(module._until_disconnect(Req(), work(), None, on_abandon=released.append))
        with pytest.raises(asyncio.CancelledError):
            await outer
        assert released == ['entry']

        async def quick():
            return 'kept'

        assert await module._until_disconnect(Req(), quick(), None, on_abandon=released.append) == 'kept'
        assert released == ['entry']  # a returned result is the caller's

    asyncio.run(go())


def load_asgi_middleware():
    stub('open_webui.env', AIOHTTP_CLIENT_SESSION_SSL=None, ENABLE_TOOL_SERVERS=True, CUSTOM_API_KEY_HEADER='x-api-key')
    stub('open_webui.internal')
    stub('open_webui.internal.db', ScopedSession=None)
    stub('open_webui.utils.auth', get_http_authorization_cred=lambda v: None)
    stub('open_webui.utils.security_headers', set_security_headers=lambda: {})
    spec = importlib.util.spec_from_file_location('asgi_under_test', ROOT / 'backend/open_webui/utils/asgi_middleware.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_opaque_origins_never_send_the_login_cookie(tmp_path):
    load_router(tmp_path, 'http://127.0.0.1:9')
    mw = load_asgi_middleware()
    seen = {}

    async def app(scope, receive, send):
        seen['cookie'] = dict(scope['headers']).get(b'cookie')
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'{}'})

    wrapped = mw.BrowserCORSMiddleware(app, allow_origins=['*'], allow_credentials=True, allow_methods=['*'], allow_headers=['*'])

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=wrapped), base_url='http://owui') as client:
            r = await client.get('/api/v1/auths/', headers={'Origin': 'null', 'Cookie': 'token=secret'})
            assert seen['cookie'] is None
            assert 'access-control-allow-credentials' not in r.headers
            assert 'access-control-allow-origin' not in r.headers
            r = await client.get('/api/v1/auths/', headers={'Origin': 'http://owui', 'Cookie': 'token=secret'})
            assert r.headers.get('access-control-allow-origin') == 'http://owui'  # normal CORS unchanged
            await client.get('/api/v1/auths/', headers={'Origin': 'http://owui', 'Cookie': 'token=secret'})
            assert seen['cookie'] == b'token=secret'
            await client.get(f'{M}/{SID}/browser/view/s1/t/x', headers={'Origin': 'null', 'Cookie': 'token=secret'})
            assert seen['cookie'] is None

    asyncio.run(go())


def test_legacy_share_redirect_skips_api_paths(tmp_path):
    load_router(tmp_path, 'http://127.0.0.1:9')
    mw = load_asgi_middleware()
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {'type': 'http.request', 'body': b''}

    async def go():
        scope = {'type': 'http', 'method': 'GET', 'path': f'{M}/{SID}/r', 'query_string': b'shared=hi', 'headers': []}
        assert await mw.AppHTTPMiddleware._redirect_legacy_url(None, scope, receive, send) is False
        scope = {**scope, 'path': '/'}
        assert await mw.AppHTTPMiddleware._redirect_legacy_url(None, scope, receive, send) is True
        assert dict(sent[0]['headers'])[b'location'] == b'/?q=hi'

    asyncio.run(go())


def test_browser_tokens_expire(tmp_path):
    captured = {}
    stub('open_webui.utils.auth', create_token=lambda data, expires_delta=None: captured.setdefault('delta', expires_delta) and 't',
         decode_token=None, get_verified_user_by_id=None)
    stub('open_webui.utils.oauth', encrypt_data=lambda d: 'enc', decrypt_data=None)
    spec = importlib.util.spec_from_file_location('browser_under_test', ROOT / 'backend/open_webui/utils/browser.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.create_browser_token('m', 'u', None, '', {'id': 's', 'token': 'c'})
    assert captured.pop('delta').total_seconds() == 7 * 24 * 3600
    module.create_browser_token('m', 'u', None, '', {'id': 'files', 'token': ''}, resource='files')
    assert captured.pop('delta').total_seconds() == 3600

    async def user(_id):
        return 'user'

    tokens = {'old': {'typ': 'browser_view', 'server': 'm', 'session': 's', 'relay': 'enc'},
              'new': {'typ': 'browser_view', 'server': 'm', 'session': 's', 'relay': 'enc', 'exp': 9e9}}
    module.decode_token = tokens.get
    module.get_verified_user_by_id = user
    sys.modules['open_webui.utils.oauth'].decrypt_data = lambda d: {}

    async def go():
        with pytest.raises(Exception) as refused:
            await module.browser_access('m', 's', 'old')  # minted without an expiry: refused
        assert getattr(refused.value, 'status_code', None) == 401
        assert (await module.browser_access('m', 's', 'new'))[0] == 'user'

    asyncio.run(go())


def test_port_html_growth_is_capped(tmp_path):
    async def fn(client, machine, module):
        r = await client.get(f'{M}/{SID}/proxy/3000/page', params={'links': '2000'})
        assert r.status_code == 200 and r.text.count(f'src="{M}/{SID}/proxy/3000/"') == 2000
        module.PORT_HTML_LIMIT = 300_000  # 12-byte links growing by the prefix pass twice the limit
        r = await client.get(f'{M}/{SID}/proxy/3000/page', params={'links': '25000'})
        assert r.status_code == 502

    with_app(tmp_path, fn)


def test_browser_sessions_from_the_machine_are_validated(tmp_path):
    async def fn(client, machine, module):
        for bad in ('id', 'token'):
            r = await client.post(f'{M}/{SID}/browser/sessions', params={'bad': bad}, json={})
            assert r.status_code == 502, bad
        r = await client.get(f'{M}/{SID}/browser/view/s1/notatoken/x')
        assert r.status_code == 401

    with_app(tmp_path, fn)


def test_file_responses_are_stricter(tmp_path):
    async def fn(client, machine, module):
        r = await client.get(f'{M}/{SID}/files/view', params={'path': '/home/user/page.html'})
        assert r.headers['content-security-policy'] == module.FILE_SANDBOX_CSP
        assert 'allow-popups' not in r.headers['content-security-policy']
        token = sys.modules['open_webui.utils.browser'].create_browser_token(SID, 'u1', None, '', {'id': 'files', 'token': ''}, resource='files')
        r = await client.get(f'{M}/{SID}/browser/view/files/{token}/home/user/page.html')
        assert r.headers['content-security-policy'] == module.FILE_SANDBOX_CSP
        r = await client.get(f'{M}/{SID}/odd', params={'kind': 'disposition'})
        assert 'content-disposition' in r.headers  # other paths: unchanged
        assert r.headers['content-security-policy'] != module.FILE_SANDBOX_CSP  # not a file route

    with_app(tmp_path, fn)


def test_files_view_download_name_is_not_the_machines(tmp_path):
    async def fn(client, machine, module):
        machine.view_disposition = True
        r = await client.get(f'{M}/{SID}/files/view', params={'path': '/home/user/page.html'})
        assert 'content-disposition' not in r.headers

    with_app(tmp_path, fn)


def test_length_edge_cases(tmp_path):
    async def fn(client, machine, module):
        r = await client.get(f'{M}/{SID}/odd', params={'kind': 'no-content'})
        assert r.status_code == 204 and 'content-length' not in r.headers or r.headers.get('content-length') == '0'
        r = await client.get(f'{M}/{SID}/odd', params={'kind': 'unicode-length'})
        assert r.status_code == 200 and r.content == b'abc'

    with_app(tmp_path, fn)


def test_chat_scoped_file_preview_url_has_no_chat(tmp_path):
    async def fn(client, machine, module):
        r = await client.post(f'{M}/{TEMPLATE}/chats/c1/files/preview')
        url = r.json()['url']
        assert url.startswith(f'{M}/{TEMPLATE}/browser/view/files/') and '/chats/' not in url

    with_app(tmp_path, fn)


def test_slow_upload_is_not_a_slow_answer(tmp_path):
    async def fn(client, machine, module):
        module.HEADER_SECONDS = 1

        async def chunks():
            for i in range(0, len(UPLOAD), len(UPLOAD) // 4 + 1):
                await asyncio.sleep(0.8)
                yield UPLOAD[i : i + len(UPLOAD) // 4 + 1]

        r = await client.post(f'{M}/{SID}/upload', content=chunks())
        assert r.status_code == 200 and r.json() == {'length': len(UPLOAD), 'same': True}

    with_app(tmp_path, fn)


def test_route_security_headers_survive_the_global_ones(tmp_path):
    load_router(tmp_path, 'http://127.0.0.1:9')
    mw = load_asgi_middleware()
    sys.modules['asgi_under_test'] = mw
    mw.set_security_headers = lambda: {
        'Referrer-Policy': 'unsafe-url',
        'Cross-Origin-Resource-Policy': 'cross-origin',
        'Content-Security-Policy': "default-src 'self'",
        'Cache-Control': 'public',
    }

    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': [
            (b'referrer-policy', b'no-referrer'), (b'cross-origin-resource-policy', b'same-origin'),
            (b'content-security-policy', b'sandbox'), (b'cache-control', b'private, no-store')]})
        await send({'type': 'http.response.body', 'body': b''})

    async def plain(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b''})

    async def go():
        wrapped = mw.AppHTTPMiddleware(app)
        wrapped._commit_session = lambda: None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=wrapped), base_url='http://owui') as client:
            r = await client.get('/api/x')
            assert r.headers['referrer-policy'] == 'no-referrer'
            assert r.headers['cross-origin-resource-policy'] == 'same-origin'
            assert r.headers.get_list('content-security-policy') == ['sandbox', "default-src 'self'"]
            assert r.headers['cache-control'] == 'private, no-store'
        wrapped = mw.AppHTTPMiddleware(plain)
        wrapped._commit_session = lambda: None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=wrapped), base_url='http://owui') as client:
            r = await client.get('/api/x')
            assert r.headers['referrer-policy'] == 'unsafe-url'  # routes without their own keep the global

    asyncio.run(go())


def test_upload_the_machine_stops_reading_ends(tmp_path):
    async def fn(client, machine, module):
        module.HEADER_SECONDS = 1

        async def chunks():
            for _ in range(512):
                yield b'u' * 65536  # 32 MiB, far past the socket buffers

        loop = asyncio.get_running_loop()
        start = loop.time()
        r = await client.post(f'{M}/{SID}/stall', content=chunks())
        assert r.status_code == 502 and 'upload stopped' in r.text
        assert loop.time() - start < 10

    with_app(tmp_path, fn)


def test_unfinished_head_tags_are_linear(tmp_path):
    async def fn(client, machine, module):
        loop = asyncio.get_running_loop()
        start = loop.time()
        r = await client.get(f'{M}/{SID}/proxy/3000/heads')
        assert r.status_code == 200 and r.text.startswith('<script>')  # no head: bridge first
        assert loop.time() - start < 3

    with_app(tmp_path, fn)


def test_files_view_never_redirects(tmp_path):
    async def fn(client, machine, module):
        r = await client.get(f'{M}/{SID}/files/view', params={'path': '/home/user/moved.mp4'})
        assert r.status_code == 302 and 'location' not in r.headers

    with_app(tmp_path, fn)


def test_upload_survives_an_early_answer(tmp_path):
    async def fn(client, machine, module):
        async def chunks():
            for i in range(0, len(UPLOAD), 65536):
                await asyncio.sleep(0.01)
                yield UPLOAD[i : i + 65536]

        r = await client.post(f'{M}/{SID}/early', content=chunks())
        assert r.status_code == 200 and r.text.endswith(f'len={len(UPLOAD)} same=True'), r.text[-80:]

    with_app(tmp_path, fn)


@pytest.mark.parametrize('to', ['/%252e%252e/%252e%252e/execute', '/%25252e%25252e/%25252e%25252e/execute', '/x/%252e%252e/%252e%252e/%252e%252e/execute'])
def test_followed_port_redirects_stay_in_the_port(tmp_path, to):
    # Follow the redirect the way a browser does and check where the machine is finally asked.
    async def fn(client, machine, module):
        r = await client.post(f'{M}/{SID}/proxy/3000/login', params={'to': to})
        location = r.headers.get('location')
        if location is None:
            return
        machine.seen.clear()
        await client.post(location)
        assert all(path.startswith('/proxy/3000/') for _m, path, _h in machine.seen), machine.seen

    with_app(tmp_path, fn)
