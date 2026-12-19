import asyncio
import base64
import contextvars
import logging
import math
import re
import time
import urllib.request
from contextlib import AsyncExitStack
from typing import Optional
from urllib.parse import urlsplit

import anyio
import httpx2
from jsonschema import Draft202012Validator, FormatChecker
from mcp import Client
from mcp.client import advertise
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED, REQUEST_TIMEOUT, ElicitRequestFormParams, ElicitResult
from open_webui.env import (
    AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL,
    AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER,
    MCP_CONNECT_PROBE_TIMEOUT,
    MCP_INITIALIZE_TIMEOUT,
)
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.mcp.apps import (
    APP_MIME_TYPE,
    MAX_APP_BYTES,
    MCPAppResult,
    app_binding,
    ui_metadata,
    ui_resource_uri,
)
from referencing import Registry

log = logging.getLogger(__name__)


def create_httpx_client(headers=None, auth=None):
    """Create the httpx2 AsyncClient that carries MCP traffic.

    Note: verify must be passed at construction time because httpx2
    configures the SSL context during __init__. AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL
    may be True, False, or an ssl.SSLContext (when a custom CA bundle path is
    configured); verify= accepts all three.

    Redirects are not configured here: the MCP SDK follows same-origin
    redirects itself and ignores the client's follow_redirects setting.
    """
    return httpx2.AsyncClient(
        headers=headers,
        auth=auth,
        verify=AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL,
        # The SDK's transport defaults: reads stay open for long-lived SSE streams.
        timeout=httpx2.Timeout(30, read=300),
    )


class MCPServerUnreachable(ConnectionError):
    """Fork: the server's host:port did not accept a TCP connection (see MCP_CONNECT_PROBE_TIMEOUT)."""


async def check_reachable(url: str) -> None:
    """Fork: fail at once when nothing accepts a TCP connection at the URL's host:port.

    Without this, a host that drops packets (machine off, or a dual-boot machine in its other OS) costs the
    SDK's discover probe plus the initialize timeout before the connection fails. Skipped when it is off,
    for URLs it cannot read and when httpx would go through a proxy (the proxy decides then).
    """
    if not MCP_CONNECT_PROBE_TIMEOUT or MCP_CONNECT_PROBE_TIMEOUT <= 0:
        return
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port or {'http': 80, 'https': 443}.get(parts.scheme)
    except ValueError:
        return
    if not host or not port:
        return
    if parts.scheme in urllib.request.getproxies() and not urllib.request.proxy_bypass(host):
        return
    try:
        # anyio (as the SDK's httpx transport): Happy Eyeballs on both uvloop and stdlib asyncio, so a hostname
        # whose first address drops packets still gets its other addresses tried. uvloop's own create_connection
        # rejects happy_eyeballs_delay.
        with anyio.fail_after(MCP_CONNECT_PROBE_TIMEOUT):
            stream = await anyio.connect_tcp(
                host, port, happy_eyeballs_delay=min(0.25, MCP_CONNECT_PROBE_TIMEOUT / 4)
            )
    except (OSError, TimeoutError) as e:
        raise MCPServerUnreachable(
            f'no TCP connection to {host}:{port} ({type(e).__name__}; probe timeout {MCP_CONNECT_PROBE_TIMEOUT:g} s)'
        ) from e
    try:
        await stream.aclose()
    except OSError:
        pass


# Fork: the model step (one model response) that issued the tool call being run; sent to the MCP server as
# _meta["openwebui/step"], so a server can tell calls written before the model saw an earlier call's result from
# calls of a later step (the Blender guard refuses the rest of a step after a restart report).
MCP_TOOL_STEP: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar('mcp_tool_step', default=None)
MCP_STEP_META_KEY = 'openwebui/step'


class MCPServerNotAnswering(ConnectionError):
    """Fork: the server accepted the connection but no MCP answer came (handshake or tool call)."""


# Fork: sessions ended after a failed call or by disconnect(); they end in the background (their DELETE may wait on a
# frozen server).
_dropped_sessions: set[asyncio.Task] = set()

# Fork: the SDK's own wait timeout (shared/jsonrpc_dispatcher.py: f"Request {method!r} timed out"); any other
# REQUEST_TIMEOUT error was sent by the server.
_SDK_TIMEOUT = re.compile(r"Request ('.*'|\".*\") timed out", re.DOTALL)


def _leaf_errors(e: BaseException) -> list[BaseException]:
    if isinstance(e, BaseExceptionGroup):
        return [leaf for sub in e.exceptions for leaf in _leaf_errors(sub)]
    return [e]


def _leaf_failure(leaf: BaseException) -> Optional[str]:
    if isinstance(leaf, (MCPServerUnreachable, httpx2.ConnectError, httpx2.ConnectTimeout)):
        return 'no connection'
    if isinstance(leaf, (TimeoutError, httpx2.TimeoutException)):
        return 'the wait timed out'
    if isinstance(leaf, MCPError):
        if leaf.code == REQUEST_TIMEOUT and _SDK_TIMEOUT.fullmatch(leaf.message):
            return 'the wait timed out'
        if leaf.code == CONNECTION_CLOSED and leaf.message == 'Connection closed':
            return 'the connection closed'
        if leaf.code == CONNECTION_CLOSED and leaf.message.startswith('SSE stream '):
            return 'the response stream ended'
        return None
    if isinstance(leaf, (httpx2.TransportError, OSError, anyio.BrokenResourceError, anyio.ClosedResourceError)):
        return 'the connection broke'
    return None


def transport_failure(e: BaseException) -> Optional[str]:
    """Fork: what the transport observed when no MCP answer arrived, or None when the server did answer (an MCP error).

    The SDK reports a dead connection as an MCPError it makes itself ("Connection closed", "SSE stream ended
    without a response") or as a task-group error around the httpx exception. A group that also holds a
    cancellation (or KeyboardInterrupt / SystemExit) is never a transport failure.
    """
    leaves = _leaf_errors(e)
    if not all(isinstance(leaf, Exception) for leaf in leaves):
        return None
    observed = {_leaf_failure(leaf) for leaf in leaves}
    for failure in ('no connection', 'the wait timed out', 'the connection closed', 'the response stream ended'):
        if failure in observed:
            return failure
    return 'the connection broke' if 'the connection broke' in observed else None


def _end_in_background(session_task: asyncio.Task) -> None:
    if not session_task.done():
        session_task.cancel()
        _dropped_sessions.add(session_task)
        session_task.add_done_callback(_dropped_sessions.discard)


def _seconds(elapsed: float) -> str:
    return f'{elapsed:.0f}' if elapsed >= 10 else f'{elapsed:.1f}'


def _address(url: str) -> str:
    try:
        parts = urlsplit(url)
        port = parts.port or {'http': 80, 'https': 443}.get(parts.scheme)
        return f'{parts.hostname}:{port}' if parts.hostname and port else url
    except ValueError:
        return url


class OAuthTokenAuth(httpx2.Auth):
    """Resolve current credentials per request and recover from a rejected token.

    On a 401, pick up a token another request already rotated in, or else force
    one refresh. A failed refresh drops the stored session so the user can sign in again.
    """

    requires_request_body = True

    def __init__(self, get_headers):
        self.get_headers = get_headers

    async def async_auth_flow(self, request):
        headers = httpx2.Headers(await self.get_headers())
        authorization = headers.get('Authorization')
        if not authorization:
            raise httpx2.RequestError('No OAuth access token available', request=request)
        request.headers.update(headers)
        response = yield request

        if response.status_code == 401:
            headers = httpx2.Headers(await self.get_headers())
            if headers.get('Authorization') == authorization:
                headers = httpx2.Headers(await self.get_headers(refresh=True))
            if headers.get('Authorization') and headers['Authorization'] != authorization:
                request.headers.update(headers)
                yield request


class MCPClient:
    def __init__(self, event_caller=None, server_name=''):
        self.client: Optional[Client] = None
        self.session_task: Optional[asyncio.Task] = None  # the latest connect's session (its handshake may still run)
        self.connect_kwargs: Optional[dict] = None
        self.event_caller = event_caller
        self.server_name = server_name
        self.instructions: Optional[str] = None
        self.tool_definitions: dict[str, dict] = {}
        # Fork: every session task still alive (a retired one ends once its calls in flight have settled, or at
        # disconnect()), the session task that owns self.client (set and cleared with it), the tool calls in flight
        # per session task, and the single-flight reconnect (the attempt number advances when an attempt is over).
        self._sessions: set[asyncio.Task] = set()
        self._client_task: Optional[asyncio.Task] = None
        self._calls: dict[Optional[asyncio.Task], int] = {}
        self._connect_lock = asyncio.Lock()
        self._connect_attempt = 0
        self._connect_error: Optional[Exception] = None

    async def elicit(self, context, params):
        try:
            if isinstance(params, ElicitRequestFormParams):
                Draft202012Validator.check_schema(params.requested_schema)
            else:
                url = urlsplit(params.url)
                if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password:
                    return ElicitResult(action='cancel')

            response = await self.event_caller(
                {
                    'type': 'request:elicitation',
                    'data': {
                        **params.model_dump(
                            mode='json', by_alias=True, include={'mode', 'message', 'requested_schema', 'url'}
                        ),
                        'server_name': self.server_name,
                    },
                }
            )
            if not isinstance(response, dict) or response.get('action') not in ('accept', 'decline', 'cancel'):
                return ElicitResult(action='cancel')

            content = None
            if response['action'] == 'accept' and isinstance(params, ElicitRequestFormParams):
                content = response.get('content')
                # Never fetch server-supplied schema references or coerce user answers.
                Draft202012Validator(
                    params.requested_schema, format_checker=FormatChecker(), registry=Registry()
                ).validate(content)
            return ElicitResult(action=response['action'], content=content)
        except Exception as e:
            log.warning('MCP elicitation failed: %s', type(e).__name__)
            return ElicitResult(action='cancel')

    async def connect(
        self,
        url: str,
        headers: Optional[dict] = None,
        auth: Optional[httpx2.Auth] = None,
        tether: Optional[dict] = None,
    ):
        self.connect_kwargs = {'url': url, 'headers': headers, 'auth': auth, 'tether': tether}
        if not tether:
            # Fork: an unreachable server fails here at once; connect_kwargs stay so a later tool call retries.
            await check_reachable(url)
        # A failed request makes the SDK cancel the task that opened the session, so it gets its own task.
        connected = asyncio.get_running_loop().create_future()
        session_task = asyncio.create_task(self.run_session(url, headers, auth, connected, tether))
        self._sessions.add(session_task)
        session_task.add_done_callback(self._sessions.discard)
        self.session_task = session_task
        try:
            await connected
        except BaseException:
            # Keep connect_kwargs so the next tool call can try again. Fork: close only the session this call started.
            await self.close_session(session_task)
            raise

    async def run_session(
        self,
        url: str,
        headers: Optional[dict],
        auth: Optional[httpx2.Auth],
        connected: asyncio.Future,
        tether: Optional[dict] = None,
    ) -> None:
        try:
            async with AsyncExitStack() as stack:
                if tether:
                    from open_webui.utils.mcp.tether import tether_transport

                    transport = tether_transport(**tether)
                else:
                    http_client = await stack.enter_async_context(create_httpx_client(headers=headers, auth=auth))
                    transport = streamable_http_client(url, http_client=http_client, max_sse_event_size=None)
                # mode='auto' (the default) probes server/discover for the stateless
                # 2026-07-28 protocol and falls back to the initialize handshake on
                # legacy servers. The read timeout bounds that handshake and every
                # later request that does not set its own; the SDK caps the probe itself.
                async with Client(
                    transport,
                    extensions=[advertise('io.modelcontextprotocol/ui', {'mimeTypes': ['text/html;profile=mcp-app']})],
                    read_timeout_seconds=MCP_INITIALIZE_TIMEOUT,
                    elicitation_callback=self.elicit if self.event_caller else None,
                ) as client:
                    try:
                        # Fork: only the current session is published, and it is unpublished before Client.__aexit__
                        # closes it, so no call ever picks up a dying session.
                        if self.session_task is asyncio.current_task():
                            self.client, self._client_task = client, self.session_task
                        self.instructions = client.instructions
                        connected.set_result(None)
                        await asyncio.sleep(math.inf)
                    finally:
                        if self.client is client:
                            self.client = self._client_task = None
        except Exception as e:
            if connected.done():
                log.exception("Lost connection to MCP server '%s'", self.server_name)
            else:
                connected.set_exception(e)
        finally:
            if not connected.done():
                connected.set_exception(RuntimeError('MCP client failed to connect.'))

    async def list_tool_specs(self) -> list[dict]:
        if not self.client:
            raise RuntimeError('MCP client is not connected.')

        tools = []
        cursor = None
        while True:
            result = await self.client.list_tools(cursor=cursor)
            tools.extend(result.tools)
            cursor = result.next_cursor
            if cursor is None:
                break

        tool_specs = []
        self.tool_definitions = {
            tool.name: tool.model_dump(mode='json', by_alias=True, exclude_none=True) for tool in tools
        }
        for tool in tools:
            if not tool_visible_to(self.tool_definitions[tool.name], 'model'):
                continue
            name = tool.name
            description = tool.description

            input_schema = tool.input_schema

            # TODO: handle output_schema if needed

            tool_specs.append({'name': name, 'description': description, 'parameters': input_schema})

        return tool_specs

    async def call_tool_raw(self, function_name: str, function_args: dict) -> dict:
        if not self.client and self.connect_kwargs:
            # The session ends for good when the server drops it, e.g. on a restart.
            started = time.monotonic()
            try:
                await self.reconnect()
            except Exception as e:
                error = self.failure_message(e, time.monotonic() - started, during_call=False)
                if error is None:
                    raise
                raise error from e
            if not self.client and self.connect_kwargs:
                # Fork: the session this call's reconnect brought up was lost before the call got its turn (a
                # concurrent call failed on it and retired it): the same plain message, never the raw "not connected".
                lost = MCPError(code=CONNECTION_CLOSED, message='Connection closed')
                error = self.failure_message(lost, time.monotonic() - started, during_call=False)
                if error is not None:
                    raise error from lost
        # Fork: the call is counted on the session that owns the client it uses (a newer connect may be running).
        client, session_task = self.client, self._client_task
        if not client:
            raise RuntimeError('MCP client is not connected.')

        # math.inf is the SDK's own "no timeout"; None would fall back to MCP_INITIALIZE_TIMEOUT.
        tool_call_timeout = math.inf
        if AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER is not None and AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER > 0:
            tool_call_timeout = AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER

        started = time.monotonic()
        self._calls[session_task] = self._calls.get(session_task, 0) + 1
        try:
            step = MCP_TOOL_STEP.get()
            result = await client.call_tool(
                function_name,
                function_args,
                read_timeout_seconds=tool_call_timeout,
                meta={MCP_STEP_META_KEY: step} if step else None,
            )
        except Exception as e:
            error = self.failure_message(e, time.monotonic() - started, during_call=True)
            if error is None:
                raise
            # Fork: the session may be dead without ending (seen with initialize-handshake servers): retire it, so
            # the next call connects again instead of reusing it.
            self.retire_session(session_task)
            raise error from e
        finally:
            self._calls[session_task] -= 1
            if not self._calls[session_task]:
                del self._calls[session_task]
                self._end_if_retired(session_task)
        if not result:
            raise Exception('No result returned from MCP tool call.')

        return result.model_dump(mode='json', by_alias=True, exclude_none=True)

    def failure_message(self, e: Exception, elapsed: float, during_call: bool) -> Optional[ConnectionError]:
        """Fork: one plain, factual message for a (re)connect or tool call that got no MCP answer.

        None leaves the exception as it is: an MCP error the server sent, a tether server, or a call that
        failed for another reason.
        """
        if not self.connect_kwargs or self.connect_kwargs.get('tether'):
            return None
        observed = transport_failure(e)
        if during_call and observed is None:
            return None
        server = f"MCP server '{self.server_name}'"
        address = _address(self.connect_kwargs['url'])
        waited = _seconds(elapsed)
        if during_call:
            error = MCPServerNotAnswering(
                f'{server} at {address} stopped answering during this call (no result after {waited} s; '
                f'{observed}). Whether the call finished on the server is unknown: it must not be assumed to have '
                'run or not to have run.'
            )
        elif isinstance(e, MCPServerUnreachable):
            # The connect-time wording (middleware), with the server's name.
            error = MCPServerUnreachable(f'{server} is unavailable: {e}. This call was not sent to the server.')
        elif observed == 'no connection':
            error = MCPServerUnreachable(
                f'{server} is unavailable: no connection to {address} (after {waited} s). '
                'This call was not sent to the server.'
            )
        elif observed == 'the wait timed out':
            error = MCPServerNotAnswering(
                f'{server} at {address} accepts connections but did not answer the MCP handshake (waited {waited} '
                's). The machine or the server process may be frozen or overloaded. This call was not sent to the '
                'server.'
            )
        else:
            leaf = _leaf_errors(e)[0]
            detail = f'{type(leaf).__name__}: {leaf}' if str(leaf) else type(leaf).__name__
            error = MCPServerNotAnswering(
                f'{server} at {address} accepts connections but the MCP handshake failed after {waited} s '
                f'({detail[:2000]}). This call was not sent to the server.'
            )
        # The connect-time unreachable warning is one line too; anything else keeps its traceback.
        log.warning('%s', error, exc_info=None if isinstance(error, MCPServerUnreachable) else e)
        return error

    async def reconnect(self):
        """Fork: tool calls that find no session share one connect, and its failure (single flight)."""
        attempt = self._connect_attempt
        async with self._connect_lock:
            if self.client or not self.connect_kwargs:
                return
            if attempt != self._connect_attempt and self._connect_error is not None:
                raise self._connect_error  # the connect that ran while this call waited failed
            self._connect_error = None
            try:
                await self.connect(**self.connect_kwargs)
            except Exception as e:
                self._connect_error = e  # for the calls that arrived during this attempt (a cancelled one leaves None)
                raise
            finally:
                self._connect_attempt += 1

    def retire_session(self, session_task: Optional[asyncio.Task]):
        """Fork: new calls connect again, keeping connect_kwargs; the session itself ends in the background once
        no call is in flight on it (its other calls keep running)."""
        if self._client_task is session_task:
            self.client = self._client_task = None
        if self.session_task is session_task:
            self.session_task = None
        self._end_if_retired(session_task)

    def _end_if_retired(self, session_task: Optional[asyncio.Task]):
        if session_task is None or self._calls.get(session_task):
            return
        if session_task is self.session_task or session_task is self._client_task:
            return
        _end_in_background(session_task)

    async def call_tool(self, function_name: str, function_args: dict) -> list[dict] | MCPAppResult:
        raw = await self.call_tool_raw(function_name, function_args)
        context = self.normalize_tool_result(raw)
        tool = self.tool_definitions.get(function_name, {})
        if not ui_resource_uri(tool):
            return context
        return MCPAppResult(
            embed={
                'type': 'mcp_app',
                'server_id': self.server_name,
                'tool_name': function_name,
                'binding': app_binding(self.server_name, function_name),
                'arguments': function_args,
                'result': raw,
            },
            context=context,
        )

    @staticmethod
    def normalize_tool_result(result_dict: dict) -> list[dict]:
        # Keep the raw result intact for the app, including widget-only metadata.
        result_content = list(result_dict['content'])
        texts = [item['text'] for item in result_content if item['type'] == 'text']

        if result_dict.get('isError'):
            raise Exception('\n'.join(texts) or 'MCP tool call returned an error.')

        structured_content = result_dict.get('structuredContent')
        if structured_content is None:
            return result_content

        # Compare serialized JSON: Python equality treats True and 1 as the same value.
        structured_json = JSONCodec.dumps(structured_content, sort_keys=True)
        text_jsons = []
        for text in texts:
            try:
                text_content = JSONCodec.loads(text)
            except JSONCodec.JSONDecodeError:
                text_content = text
            text_json = JSONCodec.dumps(text_content, sort_keys=True)
            if text_json == structured_json:
                return result_content
            text_jsons.append(text_json)

        # FastMCP wraps scalar/list results while keeping their original text blocks.
        values = structured_content.get('result')
        # The standalone fastmcp package sends the whole list as one text block.
        if structured_content.keys() == {'result'} and text_jsons == [JSONCodec.dumps(values, sort_keys=True)]:
            return result_content
        values = values if isinstance(values, list) else [values]
        if (
            structured_content.keys() == {'result'}
            and texts
            and len(texts) == len(values)
            and all(
                text == value or text_json == JSONCodec.dumps(value, sort_keys=True)
                for text, text_json, value in zip(texts, text_jsons, values)
            )
        ):
            return result_content

        result_content.append({'type': 'text', 'text': structured_json})
        return result_content

    async def read_ui_resource(self, uri: str) -> tuple[str, dict]:
        result = await self.read_resource(uri)
        content = next((item for item in result.get('contents', []) if item.get('uri') == uri), None)
        if not content or content.get('mimeType') != APP_MIME_TYPE:
            raise ValueError('Unsupported app resource')
        document = content.get('text')
        if document is None and isinstance(content.get('blob'), str):
            document = base64.b64decode(content['blob'], validate=True).decode('utf-8')
        if not isinstance(document, str) or not document or len(document.encode('utf-8')) > MAX_APP_BYTES:
            raise ValueError('Invalid app HTML')

        ui = ui_metadata(content)
        if not ui:
            # Some servers put CSP on resources/list rather than resources/read.
            cursor = None
            while True:
                try:
                    listing = await self.client.list_resources(cursor=cursor)
                except Exception:
                    # Listing is optional; missing policy still gets the restrictive default.
                    break
                listed = listing.model_dump(mode='json', by_alias=True, exclude_none=True)
                entry = next((item for item in listed.get('resources', []) if item.get('uri') == uri), None)
                if entry:
                    ui = ui_metadata(entry)
                    break
                cursor = listed.get('nextCursor')
                if not cursor:
                    break
        return document, ui

    async def list_resources(self, cursor: Optional[str] = None) -> Optional[dict]:
        if not self.client:
            raise RuntimeError('MCP client is not connected.')

        result = await self.client.list_resources(cursor=cursor)
        if not result:
            raise Exception('No result returned from MCP list_resources call.')

        result_dict = result.model_dump(mode='json', by_alias=True, exclude_none=True)
        resources = result_dict.get('resources', [])

        return resources

    async def read_resource(self, uri: str) -> Optional[dict]:
        if not self.client:
            raise RuntimeError('MCP client is not connected.')

        result = await self.client.read_resource(uri)
        if not result:
            raise Exception('No result returned from MCP read_resource call.')
        result_dict = result.model_dump(mode='json', by_alias=True, exclude_none=True)

        return result_dict

    async def disconnect(self):
        """Clean up and close the session, and stop later tool calls from reconnecting.

        This method is idempotent — calling it multiple times or on a
        client that was never connected is safe.
        """
        self.connect_kwargs = None
        # Fork: unpublish first, so no cancelled session's client stays published.
        self.client = self._client_task = None
        # Fork: retired and replaced sessions end too, in the background (a frozen server must not hold the turn).
        for session_task in list(self._sessions):
            if session_task is not self.session_task:
                _end_in_background(session_task)
        await self.close_session()

    async def close_session(self, session_task: Optional[asyncio.Task] = None):
        """Close the current session, or (fork) only the given one: never a session another caller made."""
        session_task = session_task or self.session_task
        if session_task is None:
            return

        # Prevent double-close from concurrent callers
        # Fork: the client is cleared only by the session that owns it (as in retire_session).
        if self._client_task is session_task:
            self.client = self._client_task = None
        if self.session_task is session_task:
            self.session_task = None
        session_task.cancel()

        try:
            await session_task
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
        except Exception as exc:
            log.debug('MCPClient.disconnect() error: %s', exc)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.disconnect()


def tool_visible_to(tool: dict, visibility: str) -> bool:
    meta = tool.get('_meta') or {}
    ui = (meta.get('ui') or {}) if isinstance(meta, dict) else {}
    allowed = ui.get('visibility', ['model', 'app']) if isinstance(ui, dict) else []
    return isinstance(allowed, list) and visibility in allowed
