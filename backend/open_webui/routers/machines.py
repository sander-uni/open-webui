"""Machines: Open Terminal servers that Open WebUI reaches and proxies.

Mounted at /api/v1/machines.

Routes:
  /ssh/...                       — add, upgrade, restart and remove machines over SSH (admin)
  GET  /                         — list machines the user has access to
  *    /{server_id}/{path:path}  — proxy request to the machine's Open Terminal
"""

import asyncio
import inspect
import json
import logging
import re
from contextlib import suppress
from html import escape
import posixpath
from urllib.parse import quote, unquote, urljoin, urlsplit

import aiohttp
import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from multidict import CIMultiDict
from open_webui.config import MACHINE_PROXY_HEADERS
from open_webui.env import AIOHTTP_CLIENT_SESSION_SSL, ENABLE_TOOL_SERVERS
from open_webui.events import EVENTS, publish_event
from open_webui.models.groups import Groups
from open_webui.routers.templates import router as templates_router
from open_webui.utils.access_control import has_connection_access
from open_webui.utils.auth import get_admin_user, get_verified_user, get_verified_user_by_token
from open_webui.utils.browser import browser_access, create_browser_token
from open_webui.utils.tether import RelayInterrupted, get_machine_connections
from open_webui.utils.headers import bearer_auth_header, normalize_bearer_token
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils import terminal_media_cache  # fork
from open_webui.utils.machines import MachineError, managed, local as local_machines, ssh as ssh_machines
from open_webui.utils.machines.managed import describe
from open_webui.utils.machines import (
    get_machine_client,
    find_machine_connection,
    machine_headers,
    get_machine_url,
    machine_chat_uploads,
)
from pydantic import BaseModel, Field
from starlette.requests import ClientDisconnect
from yarl import URL

log = logging.getLogger(__name__)

router = APIRouter()
router.include_router(templates_router, prefix='/templates')

ADMIN_API_PATHS = ('api/v1/policies', 'api/v1/status', 'api/v1/terminals')

# fork (72deace65, ported to machines): the machine is a sandbox and everything it sends is
# untrusted. Only these response headers reach the browser; everything else (Set-Cookie, CSP,
# HSTS, Clear-Site-Data, Refresh, Link, CORS, ...) is dropped.
FORWARDED_RESPONSE_HEADERS = frozenset(
    (
        'content-type',
        'content-disposition',
        'content-language',
        'etag',
        'last-modified',
        'vary',
        'accept-ranges',
        'content-range',
        'location',  # rewritten by _proxy_location, dropped when it would leave the machine
    )
)
# Browser views are fetched by their own sandboxed (opaque-origin) pages and authorized by the
# token in their URL, never by a cookie: they may allow any origin, but never credentials.
BROWSER_CORS_HEADERS = frozenset(
    (
        'access-control-allow-origin',  # '*' only
        'access-control-allow-methods',
        'access-control-allow-headers',
        'access-control-expose-headers',
        'access-control-max-age',
    )
)
# Whatever the machine sends runs as an opaque origin, even when opened directly in a tab (the
# preview iframes use the same sandbox by default), so it can never read Open WebUI's storage or
# call its API as the user. The global middleware keeps this CSP and this no-store.
SANDBOX_RESPONSE_HEADERS = {
    'Content-Security-Policy': 'sandbox allow-scripts allow-forms allow-popups allow-modals allow-downloads',
    'X-Content-Type-Options': 'nosniff',
    # Responses are per user; the machine cannot make them cacheable for anyone else.
    'Cache-Control': 'private, no-store',
    # Browser-view and file-preview URLs carry their token in the path.
    'Referrer-Policy': 'no-referrer',
}
# Files (previews of what the agent wrote, opened in a tab or a preview frame) get no popups or
# dialogs: nothing a file needs, and a popup at Open WebUI's address is a phishing page.
FILE_SANDBOX_CSP = 'sandbox allow-scripts allow-forms allow-downloads'
# Open Terminal's browser session ids (token_hex) and capabilities (token_urlsafe). Anything else
# from the machine is refused before it is signed into a browser token or put into a URL.
BROWSER_ID = re.compile(r'[A-Za-z0-9_-]{1,256}')
# Bodies Open WebUI rewrites are read into memory first, so they have a limit; everything else
# is streamed. The machine's own browser view rewrites pages up to 16 MiB.
SESSION_JSON_LIMIT = 1024 * 1024
PORT_HTML_LIMIT = 16 * 1024 * 1024
# How long the machine may take to start answering; the body itself has no total limit.
HEADER_SECONDS = 300


class _TooLarge(Exception):
    pass


# ---------------------------------------------------------------------------
# Managed machines (admin): Open WebUI installs Open Terminal on a machine it reaches by SSH,
# or on this computer (experimental). /managed/{id}/... works for both kinds.
# Registered before the /{server_id}/... proxy routes so they are not forwarded upstream.
# ---------------------------------------------------------------------------

_ssh_tasks: set[asyncio.Task] = set()  # keep provisioning tasks referenced until they finish

SSH_HOST = r'^[A-Za-z0-9.\-:\[\]]{1,253}$'
SSH_USER = r'^[a-z_][a-z0-9_.\-]{0,31}$'
SSH_MACHINE_ID = r'^m_[0-9a-f]{8}$'


class SSHTarget(BaseModel):
    host: str = Field(pattern=SSH_HOST)
    port: int = Field(22, ge=1, le=65535)
    username: str = Field(pattern=SSH_USER)


class Pinned(SSHTarget):
    host_key: str = Field(pattern=r'^ssh-[a-z0-9-]+ [A-Za-z0-9+/=]+$|^ecdsa-sha2-nistp\d+ [A-Za-z0-9+/=]+$')


class InstallKeyForm(Pinned):
    id: str = Field(pattern=SSH_MACHINE_ID)
    public_key: str
    # One of these logs in once to add Open WebUI's key. Neither is stored.
    password: str = Field('', max_length=1024)
    private_key: str = Field('', max_length=16384)
    passphrase: str = Field('', max_length=1024)


class CreateForm(Pinned):
    id: str = Field(pattern=SSH_MACHINE_ID)
    name: str = Field('', max_length=100)
    version: str = Field('latest', max_length=20)  # 'latest' or an exact Open Terminal version
    start_dir: str = Field('', max_length=1024)
    flags: str = Field('', max_length=1024)  # extra flags for `open-terminal run`
    # For `open-terminal install-deps`: dependency sets it knows by name, and apt packages. Needs passwordless sudo.
    deps: list[str] = Field(default_factory=list, max_length=16)
    packages: list[str] = Field(default_factory=list, max_length=64)


class LocalForm(BaseModel):
    id: str = Field(pattern=SSH_MACHINE_ID)  # picked by the browser so it can follow progress from the start
    name: str = Field('', max_length=100)
    version: str = Field('latest', max_length=20)
    start_dir: str = Field('', max_length=1024)  # empty: the project folder Open WebUI picks
    flags: str = Field('', max_length=1024)


class UpgradeForm(BaseModel):
    version: str | None = Field(None, max_length=20)  # omitted: keep the machine's current choice
    deps: list[str] | None = Field(None, max_length=16)
    packages: list[str] | None = Field(None, max_length=64)


class InstallForm(BaseModel):
    deps: list[str] = Field(default_factory=list, max_length=16)
    packages: list[str] = Field(default_factory=list, max_length=64)


class ConfigureForm(BaseModel):
    start_dir: str = Field('', max_length=1024)  # empty: the default (home over SSH)
    flags: str = Field('', max_length=1024)


def _ssh_fail(error: BaseException):
    status = 404 if str(error) == 'Unknown machine.' else 400
    raise HTTPException(status, describe(error))


def _ssh_start(coroutine):
    task = asyncio.create_task(coroutine)
    _ssh_tasks.add(task)
    task.add_done_callback(_ssh_tasks.discard)


@router.post('/ssh/keypair')
async def create_keypair(user=Depends(get_admin_user)):
    machine_id, public_key = await ssh_machines.new_keypair()
    return {'id': machine_id, 'public_key': public_key}


@router.post('/ssh/probe')
async def probe(form: SSHTarget, user=Depends(get_admin_user)):
    try:
        host_key, fingerprint = await ssh_machines.probe_host_key(form.host, form.port)
    except (TimeoutError, MachineError, OSError) as error:
        _ssh_fail(error)
    return {'host_key': host_key, 'fingerprint': fingerprint}


@router.post('/ssh/authorize')
async def install_key(form: InstallKeyForm, user=Depends(get_admin_user)):
    try:
        await ssh_machines.install_public_key(
            form.model_dump(include={'host', 'port', 'username', 'host_key'}),
            form.id,
            form.public_key,
            password=form.password,
            private_key=form.private_key,
            passphrase=form.passphrase,
        )
    except Exception as error:
        _ssh_fail(error)
    return {'status': True}  # the password or private key is not stored anywhere


@router.post('/ssh')
async def create_machine(request: Request, form: CreateForm, user=Depends(get_admin_user)):
    try:
        version = managed.requested_version(form.version)
        managed.install_args(form.deps, form.packages)
        start_dir = managed.clean_start_dir(form.start_dir) or None
        flags = managed.clean_flags(form.flags)
    except MachineError as error:
        _ssh_fail(error)
    target = form.model_dump(include={'host', 'port', 'username', 'host_key'})
    _ssh_start(
        managed.provision(
            request,
            form.id,
            user.id,
            name=form.name or form.host,
            target=target,
            version=version,
            start_dir=start_dir,
            flags=flags,
            deps=form.deps,
            packages=form.packages,
        )
    )
    return {'id': form.id, 'status': 'installing'}


@router.get('/local')
async def get_local_machine_defaults(user=Depends(get_admin_user)):
    """What adding this computer would do: where sessions start by default, and whether it is already added."""
    connections = await managed.list_connections()
    return {
        'start_dir': local_machines.default_start_dir(),
        'added': any(managed.kind(c) == 'local' for c in connections),
    }


@router.post('/local')
async def create_local_machine(request: Request, form: LocalForm, user=Depends(get_admin_user)):
    """Install Open Terminal on the computer Open WebUI runs on. Experimental; single instance only."""
    connections = await managed.list_connections()
    if any(managed.kind(c) == 'local' for c in connections):
        raise HTTPException(409, 'A local machine is already added.')
    if any(c.get('id') == form.id for c in connections):
        raise HTTPException(409, 'A machine with this id already exists.')
    try:
        version = managed.requested_version(form.version)
        start_dir = managed.clean_start_dir(form.start_dir) or None
        flags = managed.clean_flags(form.flags)
    except MachineError as error:
        _ssh_fail(error)
    _ssh_start(
        managed.provision(
            request,
            form.id,
            user.id,
            name=form.name,
            is_local=True,
            version=version,
            start_dir=start_dir,
            flags=flags,
        )
    )
    return {'id': form.id, 'status': 'installing'}


@router.post('/managed/{machine_id}/upgrade')
async def upgrade_machine(
    request: Request, machine_id: str, form: UpgradeForm | None = None, user=Depends(get_admin_user)
):
    """Install the machine's chosen Open Terminal version again ('latest' fetches the newest); also repairs."""
    try:
        await managed.get_machine(machine_id)
        version = managed.requested_version(form.version) if form and form.version is not None else None
        managed.install_args(form.deps if form else None, form.packages if form else None)
    except MachineError as error:
        _ssh_fail(error)
    _ssh_start(
        managed.provision(
            request,
            machine_id,
            user.id,
            version=version,
            deps=form.deps if form else None,
            packages=form.packages if form else None,
        )
    )
    return {'id': machine_id, 'status': 'installing'}


@router.post('/managed/{machine_id}/install')
async def install_machine_packages(request: Request, machine_id: str, form: InstallForm, user=Depends(get_admin_user)):
    """Install system packages on the machine through `open-terminal install-deps`. Needs passwordless sudo."""
    try:
        await managed.get_machine(machine_id)
        if not managed.install_args(form.deps, form.packages):
            raise MachineError('Enter what to install.')
    except MachineError as error:
        _ssh_fail(error)
    _ssh_start(managed.install(request, machine_id, user.id, form.deps, form.packages))
    return {'id': machine_id, 'status': 'installing'}


@router.post('/managed/{machine_id}/configure')
async def configure_machine(machine_id: str, form: ConfigureForm, user=Depends(get_admin_user)):
    """Change where terminal sessions start and the Open Terminal flags, then restart Open Terminal with them."""
    try:
        await managed.configure(machine_id, form.start_dir, form.flags)
    except Exception as error:
        _ssh_fail(error)
    return {'status': True}


@router.post('/managed/{machine_id}/restart')
async def restart_machine(machine_id: str, user=Depends(get_admin_user)):
    try:
        await managed.restart(machine_id)
    except Exception as error:
        _ssh_fail(error)
    return {'status': True}


@router.get('/managed/{machine_id}/logs')
async def machine_logs(machine_id: str, lines: int = 200, user=Depends(get_admin_user)):
    try:
        return {'logs': await managed.logs(machine_id, min(max(lines, 1), 2000))}
    except Exception as error:
        _ssh_fail(error)


@router.delete('/managed/{machine_id}')
async def uninstall_machine(machine_id: str, force: bool = False, user=Depends(get_admin_user)):
    """Uninstall from the machine and remove it. With force, remove it even if the machine is unreachable."""
    try:
        await managed.uninstall(machine_id)
    except Exception as error:
        if not force or str(error) == 'Unknown machine.':
            _ssh_fail(error)
        await managed.remove(machine_id)
    return {'status': True}


def _port_browser_html(body: bytes, prefix: str, port: int) -> bytes:
    """Keep port links inside the proxy and report navigation from sandboxed frames."""
    config = json.dumps({'prefix': prefix, 'origin': f'http://localhost:{port}'}).replace('<', '\\u003c')
    script = r"""
(() => {
  const config = __CONFIG__;
  const remote = (value = location.href) => {
    const url = new URL(value, location.href);
    return url.pathname.startsWith(config.prefix)
      ? config.origin + '/' + url.pathname.slice(config.prefix.length) + url.search + url.hash
      : url.href;
  };
  const destination = value => new URL(value, remote());
  const proxy = value => {
    const url = destination(value);
    return url.origin === config.origin ? config.prefix + url.pathname.slice(1) + url.search + url.hash : url.href;
  };
  const report = () => parent.postMessage({type: 'terminal-browser-state', url: remote(), title: document.title}, '*');
  for (const method of ['pushState', 'replaceState']) {
    const original = history[method].bind(history);
    history[method] = (state, title, value) => {
      try { const result = original(state, title, value == null ? value : proxy(value)); queueMicrotask(report); return result; }
      catch (error) {
        if (error.name !== 'SecurityError' || value == null) throw error;
        parent.postMessage({type: 'terminal-browser-navigate', url: destination(value).href, replace: method === 'replaceState'}, '*');
      }
    };
  }
  addEventListener('popstate', report);
  addEventListener('hashchange', report);
  document.addEventListener('click', event => {
    const link = event.target.closest?.('a[href]');
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || link.hasAttribute('download')) return;
    const url = destination(remote(link.href));
    if (!/^https?:$/.test(url.protocol)) return;
    event.preventDefault();
    parent.postMessage({type: 'terminal-browser-navigate', url: url.href}, '*');
  }, true);
  document.addEventListener('submit', event => {
    const form = event.target;
    if (form instanceof HTMLFormElement) form.action = proxy(form.getAttribute('action') || remote());
  }, true);
  const nativeFetch = window.fetch.bind(window);
  window.fetch = (input, init) => nativeFetch(input instanceof Request ? new Request(proxy(input.url), input) : proxy(input), init);
  const nativeOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function(method, url, ...rest) { return nativeOpen.call(this, method, proxy(url), ...rest); };
  addEventListener('DOMContentLoaded', () => {
    new MutationObserver(report).observe(document.querySelector('title') || document.head || document.documentElement, {childList:true,subtree:true,characterData:true});
    report();
  });
  report();
})();
""".replace('__CONFIG__', config)
    html = body.decode('utf-8', errors='replace')
    # fork: every root-relative link grows by the prefix: refuse pages that would grow past twice
    # the read limit (16 MiB of 'src="/' would otherwise become gigabytes).
    growth, budget = len(escape(prefix, quote=True)), 2 * PORT_HTML_LIMIT - len(html)
    for _ in re.finditer(r"""\b(?:href|src|action)\s*=\s*["']/(?!/)""", html, flags=re.I):
        budget -= growth
        if budget < 0:
            raise _TooLarge()
    # Root-relative assets otherwise resolve against WebUI instead of the port.
    html = re.sub(
        r"""(\b(?:href|src|action)\s*=\s*["'])/(?!/)""",
        lambda match: match[1] + escape(prefix, quote=True),
        html,
        flags=re.I,
    )
    bridge = '<script>' + script + '</script>'
    # fork: linear: only the first '<head' can match (any later one needs the same '>'), so no
    # rescans of a page full of unfinished '<head ' tags.
    head = re.search(r'<head\b', html, re.I)
    head_end = html.find('>', head.end()) if head else -1
    if head_end >= 0:
        html = html[: head_end + 1] + bridge + html[head_end + 1 :]
    else:
        html = bridge + html
    return html.encode('utf-8')


def _sanitize_proxy_path(path: str) -> str | None:
    """Sanitize a proxy path to prevent directory traversal / SSRF.

    Returns the cleaned path, or None if the path is invalid.
    Trailing slashes are preserved — many upstream frameworks treat
    ``/path`` and ``/path/`` differently.
    """
    # Decode until stable: a single unquote pass leaves %252e%252e as %2e%2e,
    # which the upstream then re-decodes into '..', bypassing the check below.
    decoded = path
    for _ in range(8):
        once = unquote(decoded)
        if once == decoded:
            break
        decoded = once
    # Fail closed: still encoded after the cap means the upstream would decode further into traversal.
    if unquote(decoded) != decoded:
        return None
    # posixpath splits on '/' only, so 'a/..\..\b' survives normpath as one component.
    # Upstreams that treat '\' as a separator would resolve it, so reject outright.
    # URL parsers also remove tabs/newlines, which can turn '.\t.' into '..'.
    if any(char in decoded for char in '\\\t\r\n'):
        return None
    had_trailing_slash = decoded.endswith('/')
    normalized = posixpath.normpath(decoded)
    # Remove any leading slashes that would reset the base
    cleaned = normalized.lstrip('/')
    # Reject if normpath resolved to parent traversal or current-dir only
    if cleaned.startswith('..') or cleaned == '.':
        return None
    # Restore trailing slash if the original path had one
    if had_trailing_slash and cleaned and not cleaned.endswith('/'):
        cleaned += '/'
    return cleaned


def _machine_mount(request: Request, server_id: str) -> str | None:
    """fork: the Open WebUI path of this machine's routes (/api/v1/machines/{server_id})."""
    marker = f'/machines/{server_id}/'
    index = request.url.path.find(marker)
    return None if index < 0 else request.url.path[: index + len(marker) - 1]


def _proxy_location(
    value: str,
    *,
    public: str,
    root: str,
    upstream_path: str,
    query: str = '',
    port: str | None = None,
    forbid_chats: bool = False,
) -> str | None:
    """fork: a machine's redirect, kept inside the proxy path it came from.

    The browser follows same-origin redirects with the user's cookie and the original method, so
    a sandbox answering ``307 Location: /api/v1/chats/`` to a DELETE would otherwise delete the
    user's chats. The target is resolved as a URL on the machine (against ``upstream_path`` and
    the request's ``query``) and must stay under the machine path ``root`` ('/' for the proxy,
    '/browser/view/{sid}/{capability}/' or '/files/serve/' for browser views); it is then served
    under ``public``, the Open WebUI path that maps to ``root``. Without a chat in the request
    (``forbid_chats``) it can never pick one. Other hosts and schemes are dropped, except an app
    behind the port proxy naming its own origin (http://localhost:{port}).
    """
    if not value or value != value.strip() or any(c in value for c in '\\\r\n\t\x00'):
        return None
    parts = urlsplit(value)
    port_root = f'/proxy/{port}' if port else ''  # the machine path of the port app's own '/'
    if parts.scheme or parts.netloc or value.startswith('//'):
        if not (port and parts.scheme.lower() == 'http' and parts.netloc.lower() == f'localhost:{port}'):
            return None
        target, ref_query, fragment = port_root + (parts.path or '/'), parts.query, parts.fragment
    elif parts.path.startswith('/'):
        # An app behind the port proxy thinks it runs at '/': its '/login' is its own.
        target, ref_query, fragment = port_root + parts.path, parts.query, parts.fragment
    else:
        # Relative, query-only and fragment-only references resolve against the current URL.
        base = 'http://machine/' + upstream_path.lstrip('/') + (f'?{query}' if query else '')
        joined = urlsplit(urljoin(base, value))
        target, ref_query, fragment = joined.path or '/', joined.query, joined.fragment
    # The router decodes the path, _sanitize_proxy_path then decodes until stable, and browsers treat
    # %2e%2e as '..': judge the path exactly as the redirected request will be judged (decoded until
    # stable, encoded separators refused at every depth), then send back a re-encoded path with no
    # dot segments in any spelling.
    decoded = target
    for _ in range(8):
        if re.search(r'%(2f|5c|00)', decoded, re.IGNORECASE):
            return None
        once = unquote(decoded)
        if once == decoded:
            break
        decoded = once
    if unquote(decoded) != decoded:  # still encoded after the cap
        return None
    if any(c in decoded for c in '\\\r\n\t\x00'):
        return None
    normalized = '/' + posixpath.normpath(decoded).lstrip('/')
    if decoded.endswith('/') and not normalized.endswith('/'):
        normalized += '/'
    if normalized == root.rstrip('/'):
        normalized = root
    if not normalized.startswith(root):
        return None
    if forbid_chats and (normalized == '/chats' or normalized.startswith('/chats/')):
        return None
    # Open WebUI's own routes under the machine path never receive a machine's redirect (a
    # same-origin redirect would carry Sec-Fetch-Site: same-origin into them).
    if root == '/' and any(
        normalized == route or normalized.startswith(route + '/') for route in ('/cached-media', '/browser/view')
    ):
        return None
    location = public.rstrip('/') + '/' + quote(normalized[len(root) :], safe="/:@!$&'()*+,;=-._~")
    if ref_query:
        location += '?' + ref_query
    if fragment:
        location += '#' + fragment
    return location


@router.api_route(
    '/{server_id}/browser/view/{sid}/{browser_token}/{path:path}',
    methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'],
)
async def browser_http(request: Request, server_id: str, sid: str, browser_token: str, path: str):
    user, data = await browser_access(server_id, sid, browser_token)
    files = data.get('resource') == 'files'
    if not files and not (BROWSER_ID.fullmatch(sid) and BROWSER_ID.fullmatch(str(data.get('capability', '')))):
        raise HTTPException(400, 'Invalid browser session')
    if files:
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            raise HTTPException(405, 'File preview tokens are read-only')
        file_path = _sanitize_proxy_path(path)
        if file_path is None:
            raise HTTPException(400, 'Invalid file path')
        path = f'files/serve/{file_path}'
        root = '/files/serve/'
    else:
        page_path = _sanitize_proxy_path(path) if path else ''
        if page_path is None:
            raise HTTPException(400, 'Invalid path')
        path = f'browser/view/{sid}/{data["capability"]}/{page_path}'
        root = f'/browser/view/{sid}/{data["capability"]}/'
    mount = _machine_mount(request, server_id)
    return await _proxy_machine(
        server_id,
        path,
        request,
        user,
        context=browser_context(data),
        browser_auth=data['relay'],
        # fork: only remote-browser pages may share with other origins; file previews never.
        browser_cors=not files,
        # fork: a redirect stays inside this view (or this file preview) and its token.
        redirects=None
        if mount is None
        else {'public': f'{mount}/browser/view/{quote(sid, safe="")}/{quote(browser_token, safe="")}', 'root': root},
    )


async def relay_from_browser(ws, upstream):
    while True:
        msg = await ws.receive()
        if msg['type'] == 'websocket.disconnect':
            return
        if msg.get('bytes') is not None:
            await upstream.send_bytes(msg['bytes'])
        elif msg.get('text') is not None:
            await upstream.send_str(msg['text'])


async def relay_to_browser(ws, upstream):
    async for msg in upstream:
        if msg.type == aiohttp.WSMsgType.TEXT:
            await ws.send_text(msg.data)
        elif msg.type == aiohttp.WSMsgType.BINARY:
            await ws.send_bytes(msg.data)
        else:
            return
    code = upstream.close_code or 1011
    await ws.close(code=1011 if code in (1005, 1006, 1015) else code)


async def watch_access(server_id, sid, browser_token, request):
    while True:
        await asyncio.sleep(10)
        current_user, data = await browser_access(server_id, sid, browser_token)
        current = await find_machine_connection(current_user, server_id, browser_context(data), request=request)
        if not current:
            return


@router.websocket('/{server_id}/browser/view/{sid}/{browser_token}/{kind}')
async def browser_ws(ws: WebSocket, server_id: str, sid: str, browser_token: str, kind: str):
    try:
        user, data = await browser_access(server_id, sid, browser_token)
        connection = await find_machine_connection(user, server_id, browser_context(data), request=ws)
        origin = ws.headers.get('origin')
        if (
            kind not in ('ws', 'stream', 'vnc')
            or data.get('resource') == 'files'
            or not ENABLE_TOOL_SERVERS
            or not connection
            # fork: ids checked before they go into the machine URL; and only Open WebUI's own pages
            # or its opaque viewer frames (Origin: null) open the relay, never another site.
            or not BROWSER_ID.fullmatch(sid)
            or not BROWSER_ID.fullmatch(str(data.get('capability', '')))
            or (origin is not None and origin != 'null' and urlsplit(origin).netloc != ws.headers.get('host'))
        ):
            raise HTTPException(403, 'Browser access denied')
        chat = data.get('chat', '')
    except HTTPException:
        await ws.close(code=4001)
        return
    await ws.accept()
    base = get_machine_url(connection).replace('https://', 'wss://').replace('http://', 'ws://')
    url = f'{base}/browser/view/{quote(sid, safe="")}/{quote(data["capability"], safe="")}/{kind}'
    headers = {'X-User-Id': user.id, 'X-Session-Id': chat, **machine_headers(connection)}
    if data['relay'].get('authorization'):
        headers['Authorization'] = data['relay']['authorization']
    tasks = []
    try:
        async with get_machine_client(
            base,
            connection.get('instance_user_id', user.id),
            service=connection.get('service', 'open_terminal'),
            cookies=data['relay'].get('cookies', {}),
            trust_env=True,
        ) as client:
            async with client.ws_connect(
                url,
                headers=headers,
                ssl=AIOHTTP_CLIENT_SESSION_SSL,
                max_msg_size=16 * 1024 * 1024,
            ) as upstream:
                tasks = [
                    asyncio.create_task(relay_from_browser(ws, upstream)),
                    asyncio.create_task(relay_to_browser(ws, upstream)),
                    asyncio.create_task(watch_access(server_id, sid, browser_token, ws)),
                ]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except aiohttp.WSServerHandshakeError as exc:
        await ws.close(code=4004 if exc.status in (401, 403, 404) else 1011)
    except Exception as exc:
        log.debug('Browser relay disconnected: %s', type(exc).__name__)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with suppress(Exception):
            await ws.close(code=1011)


@router.get('/')
async def list_machines(request: Request, user=Depends(get_verified_user)):
    """Return terminal servers the authenticated user has access to."""
    if not ENABLE_TOOL_SERVERS:
        return []

    connections = await get_machine_connections(user)
    user_group_ids = {group.id for group in await Groups.get_groups_by_member_id(user.id, include_inherited=True)}

    return [
        {
            'id': connection.get('id', ''),
            'url': '' if connection.get('owner_id') else connection.get('url', ''),
            'name': connection.get('name', ''),
            'template_id': connection.get('template_id'),
            'scope': connection.get('scope'),
            'config': {'chat_uploads': machine_chat_uploads(connection)},
        }
        for connection in connections
        if connection.get('enabled', True)
        and (connection.get('template_id') or await has_connection_access(user, connection, user_group_ids))
    ]


PROXY_METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS']


def _request_context(request: Request) -> dict:
    return {
        'instance_user_id': request.headers.get('x-terminal-user-id'),
        'chat_id': request.path_params.get('chat_id') or request.headers.get('x-session-id'),
        'model_id': request.headers.get('x-terminal-model-id'),
    }


# fork: registered before the catch-all proxy so these paths never reach the machine.
@router.get('/{server_id}/cached-media')
@router.get('/{server_id}/chats/{chat_id}/cached-media')
async def cached_machine_media(
    server_id: str,
    request: Request,
    path: str,
    prepare: bool = False,
    user=Depends(get_verified_user),
):
    """fork: play a machine's audio/video with seeking: a local copy, served with byte ranges.

    Open Terminal (0.14 and 0.18) serves files whole, without ranges. ``prepare=true`` starts the
    copy and returns its progress as JSON; without it the response is the file (waiting for the
    copy if needed).
    """
    # Cookie-authenticated: only Open WebUI's own pages may start copies or read them.
    if request.headers.get('sec-fetch-site', 'same-origin') not in ('same-origin', 'none'):
        return JSONResponse({'error': 'Not allowed from another site'}, status_code=403)
    target = await _machine_target(server_id, 'files/view', request, user, context=_request_context(request))
    if isinstance(target, Response):
        return target
    if not path.startswith('/') or '\x00' in path or len(path) > 4096:
        return JSONResponse({'error': 'Invalid path'}, status_code=400)
    base_url = target['base_url']
    # The cache talks HTTP itself; Tether, SSH and local machines play through the plain proxy.
    if not base_url.startswith(('http://', 'https://')):
        return JSONResponse({'error': 'Seekable playback is not available for this machine'}, status_code=501)
    headers = target['headers']
    key = terminal_media_cache.cache_key(
        user_id=user.id,
        server_id=server_id,
        base_url=base_url,
        # Everything that selects the instance, workspace or chat on the machine, never the key.
        context=json.dumps(sorted((k.lower(), v) for k, v in headers.items() if k.lower() != 'authorization')),
        session=target['session_id'] or '',
        path=path,
    )
    try:
        # A player that gives up stops waiting (and holding the entry) at once.
        entry = await _until_disconnect(
            request,
            terminal_media_cache.prepare(
                key=key,
                base_url=base_url,
                headers=headers,
                cookies=target['cookies'],
                path=path,
                wait=not prepare,
                owner=user.id,
                lease=not prepare,
            ),
            None,
            # A copy that finished with a reader counted just as the player left would otherwise
            # keep that reader (and the entry) forever.
            on_abandon=None if prepare else terminal_media_cache.release,
        )
    except terminal_media_cache.MediaCacheError as error:
        return JSONResponse({'error': str(error)}, status_code=error.status)
    except ClientDisconnect:
        return Response(status_code=499)
    except (aiohttp.ClientError, TimeoutError) as error:
        log.error('Machine media cache error: %s', str(error) or type(error).__name__)
        return JSONResponse({'error': 'The machine could not be reached'}, status_code=502)
    if prepare:
        return JSONResponse(terminal_media_cache.progress(entry), headers={'Cache-Control': 'no-store'})
    # prepare(lease=True) counted this reader; the response releases it however it ends
    # (seeking aborts requests all the time).
    try:
        return _LeasedFileResponse(
            entry.file,
            on_close=lambda: terminal_media_cache.release(entry),
            media_type=entry.media_type,
            headers=dict(terminal_media_cache.SECURITY_HEADERS),
            content_disposition_type='inline',
            filename=posixpath.basename(path),
        )
    except Exception:
        terminal_media_cache.release(entry)
        raise


class _LeasedFileResponse(FileResponse):
    def __init__(self, *args, on_close, **kwargs):
        super().__init__(*args, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope, receive, send):
        # FileResponse keeps reading the file after the browser leaves (the server drops the
        # sends), which a seek does all the time: stop serving on the disconnect.
        # Cancel through an AnyIO task group, not Task.cancel(): FileResponse reads in AnyIO
        # worker threads, and an asyncio cancel during such a read strands that worker for good
        # (one idle thread per unlucky seek: 722 threads after two days of video playback).
        serve_file = super().__call__
        error = None

        async def serve():
            nonlocal error
            try:
                await serve_file(scope, receive, send)
            except Exception as exc:  # raised below, unwrapped from the task group
                error = exc
            finally:  # however serving ends, the watcher stops (and the lease is released)
                group.cancel_scope.cancel()

        async def watch():
            nonlocal error
            try:
                while (await receive())['type'] != 'http.disconnect':
                    pass
            except Exception as exc:  # serving's own error, if any, wins
                if error is None:
                    error = exc
            finally:
                group.cancel_scope.cancel()

        try:
            async with anyio.create_task_group() as group:
                group.start_soon(serve)
                group.start_soon(watch)
        finally:
            self._on_close()
        if error is not None:
            raise error


@router.api_route('/{server_id}/{path:path}', methods=PROXY_METHODS)
# Register the chat route before the catch-all.
@router.api_route('/{server_id}/chats/{chat_id}/{path:path}', methods=PROXY_METHODS)
async def proxy_machine(
    server_id: str,
    path: str,
    request: Request,
    user=Depends(get_verified_user),
):
    return await _proxy_machine(server_id, path, request, user, context=_request_context(request))


async def _machine_target(server_id, path, request, user, *, context, browser_auth=None):
    """Access checks and the upstream request parts shared by the proxy and the media cache.

    Returns a dict (connection, base_url, safe_path, target_url, headers, cookies, session_id),
    or a JSONResponse refusing the request.
    """
    if not ENABLE_TOOL_SERVERS:
        return JSONResponse({'error': 'Tool servers are disabled'}, status_code=403)

    connection = await find_machine_connection(user, server_id, context, request=request)

    if connection is None:
        return JSONResponse({'error': f"Machine '{server_id}' not found"}, status_code=404)

    base_url = get_machine_url(connection)
    if not base_url:
        return JSONResponse({'error': 'Machine URL not configured'}, status_code=503)

    safe_path = _sanitize_proxy_path(path)
    if safe_path is None:
        return JSONResponse({'error': 'Invalid path'}, status_code=400)

    target_url = f'{base_url}/{safe_path}'

    # Check the path aiohttp will send, relative to the configured server root.
    base_path = URL(str(connection.get('url') or '')).path.rstrip('/')
    target_path = URL(target_url).path
    if any(
        target_path == f'{base_path}/{prefix}' or target_path.startswith(f'{base_path}/{prefix}/')
        for prefix in ADMIN_API_PATHS
    ):
        return JSONResponse({'error': 'Path not allowed'}, status_code=403)

    headers = {'X-User-Id': user.id}
    # Forward per-session cwd tracking header
    session_id = context.get('chat_id')
    if session_id:
        headers['X-Session-Id'] = session_id
    cookies = getattr(request, 'cookies', {}) if connection.get('forward_cookies', False) else {}
    auth_type = connection.get('auth_type', 'bearer')

    if browser_auth is not None:
        cookies = browser_auth.get('cookies', {})
        if browser_auth.get('authorization'):
            headers['Authorization'] = browser_auth['authorization']
    elif auth_type == 'bearer':
        headers.update(bearer_auth_header(connection.get('key', '')))
    elif auth_type == 'session':
        # fork: a cookie-authenticated request (native download, <video>) has no request.state.token.
        token = getattr(getattr(request.state, 'token', None), 'credentials', None) or request.cookies.get('token')
        if token:
            headers.update(bearer_auth_header(token))
    elif auth_type == 'system_oauth':
        # Resolve the token server-side from the caller's OAuth session; never trust a client header.
        oauth_token = None
        try:
            if request.cookies.get('oauth_session_id', None):
                oauth_token = await request.app.state.oauth_manager.get_oauth_token(
                    user.id,
                    request.cookies.get('oauth_session_id', None),
                )
        except Exception as e:
            log.error(f'Error getting OAuth token: {e}')
        if oauth_token:
            headers.update(bearer_auth_header(oauth_token.get('access_token', '')))
    # auth_type == "none": no Authorization header

    if browser_auth is not None:
        for name in (
            'accept',
            'origin',
            'access-control-request-method',
            'access-control-request-headers',
            'last-event-id',
            'range',
        ):
            if value := request.headers.get(name):
                headers[name] = value

    headers.update(machine_headers(connection))
    return {
        'connection': connection,
        'base_url': base_url,
        'safe_path': safe_path,
        'target_url': target_url,
        'headers': headers,
        'cookies': cookies,
        'session_id': session_id,
    }


async def _proxy_machine(
    server_id, path, request, user, *, context, browser_auth=None, browser_cors=False, redirects=None
):
    target = await _machine_target(server_id, path, request, user, context=context, browser_auth=browser_auth)
    if isinstance(target, Response):
        return target
    connection, base_url, safe_path = target['connection'], target['base_url'], target['safe_path']
    headers, cookies, session_id = target['headers'], target['cookies'], target['session_id']
    target_url = target['target_url']
    if request.query_params:
        target_url += f'?{request.query_params}'

    content_type = request.headers.get('content-type')
    if content_type:
        headers['Content-Type'] = content_type

    if connection.get('template_id') and safe_path == 'files/preview' and request.method == 'POST':
        browser_token = create_browser_token(
            server_id,
            user.id,
            context.get('instance_user_id'),
            session_id or '',
            {'id': 'files', 'token': ''},
            headers,
            cookies,
            resource='files',
        )
        # fork: built from the machine's own path: the browser-view route has no /chats/ form (the
        # chat is in the token), and a chat-scoped URL would send this token to the machine.
        mount = _machine_mount(request, server_id)
        if mount is None:
            return JSONResponse({'error': 'Invalid path'}, status_code=400)
        return {'url': f'{mount}/browser/view/files/{quote(browser_token, safe="")}/'}

    # fork: '/proxy/3000' is the port's root too; its prefix is built, not searched for in the URL.
    port_match = re.match(r'^proxy/(\d+)(?:/|$)', safe_path)
    mount = _machine_mount(request, server_id)
    proxy_base = None if mount is None else mount + (f'/chats/{quote(session_id, safe="")}' if session_id else '')
    if redirects is None and proxy_base is not None:
        # fork: a redirect stays inside this machine's proxy path and the request's own chat; a port
        # app's stays inside its port.
        redirects = {
            'public': proxy_base + (f'/proxy/{port_match[1]}' if port_match else ''),
            'root': f'/proxy/{port_match[1]}/' if port_match else '/',
            'port': port_match[1] if port_match else None,
            'forbid_chats': not session_id and not port_match,
        }

    # fork: no total limit; a large download only fails when the machine stops sending.
    session = get_machine_client(
        base_url,
        connection.get('instance_user_id', user.id),
        service=connection.get('service', 'open_terminal'),
        timeout=aiohttp.ClientTimeout(total=None, connect=10, sock_read=300),
        trust_env=True,
    )

    upstream_response = None
    try:
        has_body = 'content-length' in request.headers or 'transfer-encoding' in request.headers
        body_sent = asyncio.Event()
        loop = asyncio.get_running_loop()
        body_moved = [loop.time()]

        async def body():
            # Streamed to the machine; disconnect checks wait until it is read (they consume
            # request messages, which would drop body chunks).
            async for chunk in request.stream():
                yield chunk
                body_moved[0] = loop.time()
            body_sent.set()

        def upload_stalled():
            # Neither side moved the upload for HEADER_SECONDS: the machine stopped reading it or
            # the browser stopped sending it (a gone browser cannot be detected mid-upload).
            return has_body and not body_sent.is_set() and loop.time() - body_moved[0] > HEADER_SECONDS

        # fork: the wait for the machine's headers has its own deadline and ends when the browser
        # leaves (the server does not cancel this handler on a disconnect).
        upstream_response = await _until_disconnect(
            request,
            session.request(
                method=request.method,
                url=target_url,
                headers=headers,
                cookies=cookies,
                data=body() if has_body else None,
                ssl=AIOHTTP_CLIENT_SESSION_SSL,
                allow_redirects=False,
            ),
            HEADER_SECONDS,
            can_check=lambda: not has_body or body_sent.is_set(),
            stalled=upload_stalled,
        )

        # fork: only known-safe headers pass; a redirect stays inside the path it came from.
        allowed = FORWARDED_RESPONSE_HEADERS | (BROWSER_CORS_HEADERS if browser_cors else frozenset())
        if safe_path == 'files/view':
            # The download is named by what the user clicked, never by the machine, and Open Terminal's
            # files/view never redirects: a redirect could reach a response that names it.
            allowed = allowed - {'content-disposition', 'location'}
        filtered_headers = CIMultiDict()
        for key, value in upstream_response.headers.items():
            name = key.lower()
            if name not in allowed:
                continue
            if name == 'location':
                value = (
                    None
                    if redirects is None
                    else _proxy_location(value, upstream_path=safe_path, query=str(request.query_params), **redirects)
                )
                if value is None:
                    continue
            if name == 'access-control-allow-origin' and value.strip() != '*':
                continue
            filtered_headers.add(key, value)
        filtered_headers.update(MACHINE_PROXY_HEADERS)
        for key, value in SANDBOX_RESPONSE_HEADERS.items():
            filtered_headers[key] = value
        if safe_path.startswith(('files/', 'browser/view/files/')) or (browser_auth is not None and not browser_cors):
            filtered_headers['Content-Security-Policy'] = FILE_SANDBOX_CSP

        status_code = upstream_response.status
        upstream_content_type = ','.join(upstream_response.headers.getall('content-type', ())).lower()
        rewrite_session = (
            safe_path.startswith('browser/sessions') and status_code < 300 and request.method in ('GET', 'POST', 'PATCH')
        )
        port_prefix = None
        if port_match and proxy_base is not None and 'text/html' in upstream_content_type and request.method != 'HEAD':
            port_prefix = f'{proxy_base}/proxy/{port_match[1]}/'

        if rewrite_session or port_prefix:
            # The only bodies held in memory, each with a limit.
            limit = SESSION_JSON_LIMIT if rewrite_session else PORT_HTML_LIMIT
            response_body = await _until_disconnect(
                request,
                _read_limited(upstream_response, limit),
                HEADER_SECONDS,
                can_check=lambda: not has_body or body_sent.is_set(),
                stalled=upload_stalled,
            )
            if rewrite_session:
                browser_session = json.loads(response_body)
                if (
                    isinstance(browser_session, dict)
                    and browser_session.get('id')
                    and browser_session.get('token')
                    # fork: the machine's ids go into URLs and the signed token; refuse any other shape.
                    and isinstance(browser_session['id'], str)
                    and isinstance(browser_session['token'], str)
                    and BROWSER_ID.fullmatch(browser_session['id'])
                    and BROWSER_ID.fullmatch(browser_session['token'])
                ):
                    browser_session['token'] = create_browser_token(
                        server_id,
                        user.id,
                        context.get('instance_user_id'),
                        session_id or '',
                        browser_session,
                        headers,
                        cookies,
                    )
                    response_body = json.dumps(browser_session).encode()
                elif isinstance(browser_session, dict) and (browser_session.get('id') or browser_session.get('token')):
                    raise ValueError('The machine sent an invalid browser session')
            else:
                # Up to 16 MiB of regex work: off the event loop.
                response_body = await asyncio.to_thread(
                    _port_browser_html, response_body, port_prefix, int(port_match[1])
                )
            await _release(upstream_response)
            upstream_response = None
            await session.close()
            return Response(content=response_body, status_code=status_code, headers=filtered_headers)

        # fork: stream every other response (video, audio, archives, JSON too): nothing the machine
        # sends is held in memory here, and the length passes through so the browser can show
        # download progress. aiohttp decodes a compressed body, so the length is only kept when the
        # machine sent it uncompressed.
        lengths = upstream_response.headers.getall('content-length', ())
        encoded = any(v.strip().lower() not in ('', 'identity') for v in upstream_response.headers.getall('content-encoding', ()))
        if (
            len(lengths) == 1
            and lengths[0].isascii()
            and lengths[0].isdigit()
            and not encoded
            and status_code >= 200
            and status_code not in (204, 304)
        ):
            filtered_headers['Content-Length'] = lengths[0]

        response = _ClosingStreamingResponse(
            upstream_response,
            session,
            upload_done=lambda: not has_body or body_sent.is_set(),
            upload_stalled=upload_stalled,
            status_code=status_code,
            headers=filtered_headers,
        )
        upstream_response = None  # the response owns closing from here on
        return response

    except ClientDisconnect:
        await _close_after_error(upstream_response, session)
        return Response(status_code=499)
    except _TooLarge:
        await _close_after_error(upstream_response, session)
        return JSONResponse({'error': 'The machine sent too much to rewrite'}, status_code=502)
    except RelayInterrupted as error:
        await _close_after_error(upstream_response, session)
        return JSONResponse(error.result(), status_code=502)
    except (aiohttp.ClientConnectionError, TimeoutError) as error:
        await _close_after_error(upstream_response, session)
        log.error('Terminal proxy error: %s', str(error) or type(error).__name__)
        return JSONResponse({'error': f'Machine proxy error: {error}'}, status_code=502)
    except Exception as error:
        await _close_after_error(upstream_response, session)
        log.exception('Terminal proxy error: %s', error)
        return JSONResponse({'error': f'Machine proxy error: {error}'}, status_code=502)
    except BaseException:
        # Cancelled (the browser left) before a response existed: close here.
        await asyncio.shield(_close_after_error(upstream_response, session))
        raise


async def _release(upstream):
    """aiohttp's release() is sync (returning a no-op awaitable); relay clients' may be async."""
    result = upstream.release()
    if inspect.isawaitable(result):
        await result


async def _close_after_error(upstream, session):
    try:
        if upstream is not None:
            await _release(upstream)
    finally:
        await session.close()


async def _read_limited(upstream, limit: int) -> bytes:
    body = bytearray()
    async for chunk in upstream.content.iter_any():
        body += chunk
        if len(body) > limit:
            raise _TooLarge()
    return bytes(body)


async def _until_disconnect(
    request: Request, awaitable, deadline: float | None, can_check=None, on_abandon=None, stalled=None
):
    """fork: await while the browser is still connected (checked every second once ``can_check``
    allows it) and, with a deadline, at most that long after that. A disconnect raises ClientDisconnect, a
    deadline TimeoutError; the work is cancelled either way. A result that arrives but is never
    returned (the wait was cancelled or gave up meanwhile) goes to ``on_abandon``."""
    task = asyncio.ensure_future(awaitable)
    loop = asyncio.get_running_loop()
    end = None
    returned = False
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=1)
            if done:
                result = task.result()
                returned = True
                return result
            ready = can_check is None or can_check()
            # The deadline counts from the end of the upload: a slow upload is not a slow answer.
            if ready and deadline is not None and end is None:
                end = loop.time() + deadline
            if ready and await request.is_disconnected():
                raise ClientDisconnect()
            if stalled is not None and stalled():
                raise TimeoutError('The upload stopped moving')
            if end is not None and loop.time() > end:
                raise TimeoutError('The machine did not answer in time')
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        if not returned and on_abandon is not None and task.done() and not task.cancelled():
            if task.exception() is None:
                on_abandon(task.result())


class _ClosingStreamingResponse(StreamingResponse):
    """fork: streams an upstream response and always closes it and its session when the ASGI
    response ends: finished, failed while sending headers, or abandoned mid-body."""

    def __init__(self, upstream, session, upload_done=None, upload_stalled=None, **kwargs):
        super().__init__(content=upstream.content.iter_any(), **kwargs)
        self._upstream = upstream
        self._session = session
        self._upload_done = upload_done
        self._upload_stalled = upload_stalled

    async def __call__(self, scope, receive, send):
        async def gated_receive():
            # A machine may answer before the upload ends; the upload still owns the request's
            # messages until then (a second reader would take its chunks). A stalled upload ends the
            # response like a disconnect; a browser that leaves mid-upload fails the upload itself.
            while self._upload_done is not None and not self._upload_done():
                if self._upload_stalled is not None and self._upload_stalled():
                    return {'type': 'http.disconnect'}
                await asyncio.sleep(1)
            return await receive()

        try:
            await super().__call__(scope, gated_receive, send)
        finally:
            await asyncio.shield(_close_after_error(self._upstream, self._session))


# WebSocket proxy for interactive terminal sessions


async def _resolve_authenticated_connection(ws: WebSocket, server_id: str):
    """Authenticate a WebSocket via first-message auth and resolve the terminal server.

    The client must send ``{"type": "auth", "token": "<jwt>"}`` as its first
    message after connecting.

    Returns ``(user, connection, chat_id, token)`` on success, or ``None`` after
    closing *ws* with an appropriate error code.
    """
    # First-message authentication
    try:
        raw = await asyncio.wait_for(ws.receive_text(), timeout=10.0)
        payload = JSONCodec.loads(raw)
        if payload.get('type') != 'auth':
            await ws.close(code=4001, reason='Expected auth message')
            return None
        token = payload.get('token', '')
    except (TimeoutError, JSONCodec.JSONDecodeError):
        await ws.close(code=4001, reason='Auth timeout or invalid payload')
        return None
    except WebSocketDisconnect:
        return None
    except Exception:
        await ws.close(code=4001, reason='Invalid token')
        return None

    ws.state.auth = payload
    result = await _resolve_machine_access(ws, server_id, token)
    if result is None:
        return None
    user, connection = result
    chat_id = payload.get('chat_id', '')
    return user, connection, chat_id if isinstance(chat_id, str) else '', token


async def _resolve_machine_access(ws: WebSocket, server_id: str, token: str):
    """Resolve current access for both the handshake and an open terminal session."""
    if not ENABLE_TOOL_SERVERS:
        await ws.close(code=4003, reason='Tool servers are disabled')
        return None

    try:
        user = await get_verified_user_by_token(token, getattr(ws.app.state, 'redis', None))
        if user is None:
            await ws.close(code=4001, reason='Invalid token')
            return None
    except Exception:
        await ws.close(code=4001, reason='Invalid token')
        return None

    # Resolve the machine
    try:
        connection = await find_machine_connection(user, server_id, socket_metadata(ws), request=ws)
    except HTTPException as exc:
        await ws.close(code=4003, reason=str(exc.detail))
        return None

    if connection is None:
        if server_id.startswith('tether:'):
            await ws.close(code=1013, reason='Tether is offline. Reconnecting.')
        else:
            await ws.close(code=4004, reason='Machine not found')
        return None

    return user, connection


@router.websocket('/{server_id}/events')
async def ws_events(ws: WebSocket, server_id: str):
    await _proxy_terminal_websocket(ws, server_id)


@router.websocket('/{server_id}/desktop/stream')
async def desktop_ws(ws: WebSocket, server_id: str):
    await _proxy_terminal_websocket(ws, server_id, stream_path='desktop/stream')


@router.websocket('/{server_id}/desktop/audio')
async def desktop_audio_ws(ws: WebSocket, server_id: str):
    await _proxy_terminal_websocket(ws, server_id, stream_path='desktop/audio')


@router.websocket('/{server_id}/execute')
async def ws_processes(ws: WebSocket, server_id: str):
    await _proxy_terminal_websocket(ws, server_id, stream_path='execute')


@router.websocket('/{server_id}/execute/{process_id}/status')
async def ws_process_output(ws: WebSocket, server_id: str, process_id: str):
    from urllib.parse import quote

    await _proxy_terminal_websocket(ws, server_id, stream_path=f'execute/{quote(process_id, safe="")}/status')


@router.websocket('/{server_id}/api/terminals/{session_id}')
async def ws_terminal(ws: WebSocket, server_id: str, session_id: str):
    await _proxy_terminal_websocket(ws, server_id, session_id)


async def _proxy_terminal_websocket(
    ws: WebSocket,
    server_id: str,
    session_id: str | None = None,
    stream_path: str = 'events',
):
    """Proxy terminal sessions and filesystem notifications to a terminal server.

    Uses first-message auth: the client sends ``{"type": "auth", "token": "<jwt>"}``
    as its first message. The proxy validates the JWT, then connects to the
    upstream terminal server using the configured terminal auth mode.
    """
    await ws.accept()

    result = await _resolve_authenticated_connection(ws, server_id)
    if result is None:
        return
    user, connection, chat_id, token = result

    base_url = get_machine_url(connection)
    if not base_url:
        await ws.close(code=4003, reason='Machine URL not configured')
        return

    # Build upstream WebSocket URL (no token in URL)
    ws_base = base_url.replace('https://', 'wss://').replace('http://', 'ws://')

    upstream_params = {}
    # For orchestrator-backed servers, pass user_id
    upstream_params['user_id'] = connection.get('instance_user_id', user.id)
    if stream_path.startswith('execute/'):
        for key in ('offset', 'tail'):
            if key in ws.query_params:
                upstream_params[key] = ws.query_params[key]
    upstream_headers = {'X-User-Id': user.id, 'X-Session-Id': chat_id, **machine_headers(connection)}
    import urllib.parse

    # Encode session_id as an opaque path segment so it cannot smuggle '?'/'#'/'&' (at any
    # decode depth) and inject an attacker-chosen user_id ahead of the one appended below.
    upstream_path = (
        f'api/terminals/{urllib.parse.quote(session_id, safe="")}' if session_id is not None else stream_path
    )
    upstream_url = f'{ws_base}/{upstream_path}'
    if upstream_params:
        upstream_url += f'?{urllib.parse.urlencode(upstream_params)}'

    request = Request({**ws.scope, 'type': 'http', 'method': 'GET'})
    opened = False
    session = get_machine_client(
        base_url, connection.get('instance_user_id', user.id), service=connection.get('service', 'open_terminal')
    )
    try:
        async with session.ws_connect(
            upstream_url,
            headers=upstream_headers,
            ssl=AIOHTTP_CLIENT_SESSION_SSL,
        ) as upstream:
            import json as _json

            # First-message auth to the machine's Open Terminal
            auth_type = connection.get('auth_type', 'bearer')
            if auth_type == 'bearer':
                key = normalize_bearer_token(connection.get('key', ''))
                await upstream.send_str(_json.dumps({**ws.state.auth, 'token': key}))
            else:
                await upstream.send_str(_json.dumps({**ws.state.auth, 'token': ''}))

            if session_id is not None:
                await publish_event(
                    request,
                    EVENTS.TERMINAL_SESSION_OPENED,
                    actor=user,
                    subject_id=session_id,
                    subject_type='terminal.session',
                    data={'server_id': server_id},
                )
                opened = True

            async def _client_to_upstream():
                """Forward client → upstream."""
                try:
                    while True:
                        msg = await ws.receive()
                        if msg['type'] == 'websocket.disconnect':
                            break
                        elif 'bytes' in msg and msg['bytes']:
                            await upstream.send_bytes(msg['bytes'])
                        elif 'text' in msg and msg['text']:
                            await upstream.send_str(msg['text'])
                except Exception:
                    with suppress(Exception):
                        await ws.close(code=1011, reason='Terminal connection interrupted. Reconnecting.')

            async def _upstream_to_client():
                """Forward upstream → client."""
                try:
                    async for msg in upstream:
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            await ws.send_bytes(msg.data)
                        elif msg.type == aiohttp.WSMsgType.TEXT:
                            await ws.send_text(msg.data)
                        elif msg.type in (
                            aiohttp.WSMsgType.CLOSE,
                            aiohttp.WSMsgType.ERROR,
                        ):
                            break
                    code = upstream.close_code or 1011
                    await ws.close(code=1011 if code in (1005, 1006, 1015) else code)
                except Exception:
                    with suppress(Exception):
                        await ws.close(code=1011, reason='Terminal connection interrupted. Reconnecting.')

            async def _watch_access():
                try:
                    while True:
                        # Poll current state so revocation also works across workers.
                        await asyncio.sleep(10)
                        if await _resolve_machine_access(ws, server_id, token) is None:
                            return
                except Exception:
                    log.exception('Terminal access recheck failed')
                    with suppress(Exception):
                        await ws.close(code=1011, reason='Terminal access check unavailable. Reconnecting.')

            # End the proxy as soon as any task finishes (e.g. a
            # graceful upstream CLOSE) and cancel the rest, which would
            # otherwise hang on a blocked ws.receive() until the browser leaves.
            tasks = [
                asyncio.create_task(_client_to_upstream()),
                asyncio.create_task(_upstream_to_client()),
                asyncio.create_task(_watch_access()),
            ]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except Exception as e:
        log.exception('Terminal WebSocket proxy error: %s', e)
        status = getattr(e, 'status', getattr(e, 'status_code', None))
        code = {401: 4001, 403: 4003, 404: 4004}.get(status, 1011)
        with suppress(Exception):
            await ws.close(code=code)
    finally:
        await session.close()
        if opened:
            await publish_event(
                request,
                EVENTS.TERMINAL_SESSION_CLOSED,
                actor=user,
                subject_id=session_id,
                subject_type='terminal.session',
                data={'server_id': server_id},
            )
        try:
            await ws.close()
        except Exception:
            pass


def browser_context(data):
    return {'instance_user_id': data.get('instance_user'), 'chat_id': data.get('chat'), 'model_id': data.get('model')}


def socket_metadata(ws):
    auth = getattr(ws.state, 'auth', {})
    return {
        'instance_user_id': auth.get('instance_user_id'),
        'chat_id': auth.get('chat_id'),
        'model_id': auth.get('model_id'),
    }
