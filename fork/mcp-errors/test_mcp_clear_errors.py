"""fork (MCP clear errors): when an MCP server stops answering, the model gets one plain, factual message instead of
raw transport errors ("SSE stream ended without a response", "Connection closed", "unhandled errors in a TaskGroup").
Real sockets on 127.0.0.1 and a real MCP server (mcp_test_server.py, a subprocess), tiny timeouts; every case runs
under stdlib asyncio AND uvloop, with the SDK's default connect mode (auto) and the initialize handshake (legacy,
as handshake-era servers such as the Blender MCP bridge).
Run (no pytest needed): PYTHONPATH=backend <open webui venv python> fork/mcp-errors/test_mcp_clear_errors.py [asyncio] [uvloop]
"""

import asyncio
import functools
import logging
import os
import pathlib
import signal
import socket
import subprocess
import sys
import tempfile
import time

os.environ.setdefault('WEBUI_SECRET_KEY', 'test')
os.environ.setdefault('DATA_DIR', tempfile.mkdtemp(prefix='mcp-errors-data-'))

import httpx2  # noqa: E402
import uvloop  # noqa: E402
from mcp.shared.exceptions import MCPError  # noqa: E402

import open_webui.utils.mcp.client as C  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
READ, INIT, PROBE = 2.0, 1.5, 0.5  # httpx read timeout, MCP handshake timeout, TCP probe timeout (s)
MESSAGES = {}
records = []


class Capture(logging.Handler):
    def emit(self, record):
        records.append(record)


logging.getLogger().handlers = []
logging.getLogger().addHandler(logging.NullHandler())
client_log = logging.getLogger(C.__name__)
client_log.addHandler(Capture())
client_log.propagate = False

_original_httpx_client = C.create_httpx_client
_original_client = C.Client


def setup(mode):
    def short_reads(headers=None, auth=None):
        client = _original_httpx_client(headers, auth)
        client.timeout = httpx2.Timeout(5, read=READ)
        return client

    C.create_httpx_client = short_reads
    C.MCP_INITIALIZE_TIMEOUT = INIT
    C.MCP_CONNECT_PROBE_TIMEOUT = PROBE
    C.Client = functools.partial(_original_client, mode='legacy') if mode == 'legacy' else _original_client


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, port):
        self.port, self.markers = port, pathlib.Path(tempfile.mkdtemp(prefix='mcp-errors-'))
        self.url = f'http://127.0.0.1:{port}/mcp'
        self.proc = None

    async def start(self):
        (self.markers / 'block-started').unlink(missing_ok=True)
        self.proc = subprocess.Popen(
            [sys.executable, str(HERE / 'mcp_test_server.py'), str(self.port), str(self.markers)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(200):
            try:
                socket.create_connection(('127.0.0.1', self.port), 0.1).close()
                return self
            except OSError:
                await asyncio.sleep(0.05)
        raise RuntimeError('test server did not start')

    async def block_started(self):
        for _ in range(200):
            if (self.markers / 'block-started').exists():
                return
            await asyncio.sleep(0.05)
        raise RuntimeError('block tool did not start')

    def kill(self):
        if self.proc and self.proc.poll() is None:
            os.kill(self.proc.pid, signal.SIGCONT)
            self.proc.kill()
            self.proc.wait()


async def expect(coro, cls, *parts):
    started = time.monotonic()
    try:
        await coro
    except BaseException as e:  # noqa: BLE001 - the test inspects whatever came out
        elapsed = time.monotonic() - started
        assert type(e) is cls, f'expected {cls.__name__}, got {type(e).__name__}: {e}'
        for part in parts:
            assert part in str(e), f'{part!r} not in {str(e)!r}'
        return str(e), elapsed, e
    raise AssertionError(f'expected {cls.__name__}, the call succeeded')


async def ok(client, x):
    result = await client.call_tool('ok', {'x': x})
    assert result == [{'type': 'text', 'text': f'ok {x}'}], result


def name(port):
    return f"MCP server 'blender' at 127.0.0.1:{port}"


async def case_a_nothing_listening(mode):
    port = free_port()
    client = C.MCPClient(server_name='blender')
    # Chat start (middleware, tool specs) keeps the existing wording.
    text, _, _ = await expect(client.connect(url=f'http://127.0.0.1:{port}/mcp'), C.MCPServerUnreachable)
    assert text.startswith(f'no TCP connection to 127.0.0.1:{port} '), text
    # A tool call reconnects and the model sees the server's name.
    text, elapsed, e = await expect(
        client.call_tool('ok', {'x': '1'}),
        C.MCPServerUnreachable,
        f"MCP server 'blender' is unavailable: no TCP connection to 127.0.0.1:{port}",
        'This call was not sent to the server.',
    )
    assert isinstance(e.__cause__, C.MCPServerUnreachable), repr(e.__cause__)
    assert elapsed < 1, elapsed
    MESSAGES[f'1 (re)connect: no TCP connection ({mode})'] = text
    await client.disconnect()


async def case_b_silent_listener(mode):
    # The kernel accepts TCP connections (listen backlog) but no process ever answers: a frozen machine.
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(64)
        port = listener.getsockname()[1]
        url = f'http://127.0.0.1:{port}/mcp'
        client = C.MCPClient(server_name='blender')
        started = time.monotonic()
        try:
            await client.connect(url=url)
            raise AssertionError('connect succeeded')
        except Exception as e:
            # Chat start is unchanged (middleware logs it and shows "Failed to connect").
            assert not isinstance(e, C.MCPServerNotAnswering), e
        print(f'      chat-start connect failed after {time.monotonic() - started:.1f} s (unchanged)')
        before = len(records)
        text, elapsed, e = await expect(
            client.call_tool('ok', {'x': '1'}),
            C.MCPServerNotAnswering,
            f'{name(port)} accepts connections but did not answer the MCP handshake (waited ',
            'This call was not sent to the server.',
        )
        assert 'TaskGroup' not in text and e.__cause__ is not None
        assert any(r.levelno == logging.WARNING and r.exc_info for r in records[before:]), 'no warning with traceback'
        assert elapsed < READ + INIT + 2, elapsed
        MESSAGES[f'2 (re)connect: TCP accepted, no MCP handshake answer ({mode})'] = text
        assert client.connect_kwargs and client.connect_kwargs['url'] == url  # the next call tries again
        await client.disconnect()


async def case_c_blocking_tool(mode, server):
    client = C.MCPClient(server_name='blender')
    await client.connect(url=server.url)
    await ok(client, '1')
    text, elapsed, e = await expect(
        client.call_tool('block', {}),
        C.MCPServerNotAnswering,
        f'{name(server.port)} stopped answering during this call (no result after ',
        'Whether the call finished on the server is unknown',
    )
    assert READ - 0.2 < elapsed < READ + 2, elapsed
    assert isinstance(e.__cause__, MCPError), repr(e.__cause__)
    MESSAGES[f'3 during a call: tool never answers ({mode})'] = text
    # The server itself is fine: the next call connects again and works.
    await ok(client, '2')
    await client.disconnect()


async def case_d_e_killed_and_back(mode, server):
    client = C.MCPClient(server_name='blender')
    await client.connect(url=server.url)
    await ok(client, '1')
    call = asyncio.create_task(client.call_tool('block', {}))
    await server.block_started()
    server.kill()
    text, elapsed, _ = await expect(
        call, C.MCPServerNotAnswering, f'{name(server.port)} stopped answering during this call'
    )
    MESSAGES[f'3 during a call: server killed mid-call ({mode})'] = text
    # (e) server down: the next call says so (with the name); server back: the next call works, same chat/client.
    await expect(client.call_tool('ok', {'x': '2'}), C.MCPServerUnreachable, "MCP server 'blender' is unavailable")
    await server.start()
    await ok(client, '3')
    await ok(client, '4')
    await client.disconnect()


async def case_h_frozen_server(mode, server):
    """The incident: the machine freezes (SIGSTOP: the kernel still accepts connections, nothing answers)."""
    client = C.MCPClient(server_name='blender')
    await client.connect(url=server.url)
    await ok(client, '1')
    os.kill(server.proc.pid, signal.SIGSTOP)
    try:
        text, elapsed, _ = await expect(
            client.call_tool('ok', {'x': '2'}),
            C.MCPServerNotAnswering,
            f'{name(server.port)} stopped answering during this call',
        )
        MESSAGES[f'3 during a call: machine frozen ({mode})'] = text
        text, elapsed, _ = await expect(
            client.call_tool('ok', {'x': '3'}),
            C.MCPServerNotAnswering,
            f'{name(server.port)} accepts connections but did not answer the MCP handshake',
        )
        assert elapsed < READ + INIT + 2, elapsed
    finally:
        os.kill(server.proc.pid, signal.SIGCONT)
    await ok(client, '4')
    # A tool that never answers, then the machine freezes: the dropped session's teardown must not hold the next
    # call (its DELETE waits on the frozen server in the background).
    await expect(client.call_tool('block', {}), C.MCPServerNotAnswering, 'stopped answering during this call')
    os.kill(server.proc.pid, signal.SIGSTOP)
    try:
        _, elapsed, _ = await expect(
            client.call_tool('ok', {'x': '5'}), C.MCPServerNotAnswering, 'did not answer the MCP handshake'
        )
        assert elapsed < READ + INIT + 2, elapsed
    finally:
        os.kill(server.proc.pid, signal.SIGCONT)
    await ok(client, '6')
    await client.disconnect()


async def case_f_tool_error(mode, server):
    client = C.MCPClient(server_name='blender')
    await client.connect(url=server.url)
    session = client.session_task
    text, _, e = await expect(client.call_tool('fail', {}), Exception, 'the tool says no')
    assert 'MCP server' not in text and e.__cause__ is None, text
    assert client.session_task is session  # a tool-level error keeps the session
    await ok(client, '1')
    await client.disconnect()


async def case_g_cancel(mode, server):
    client = C.MCPClient(server_name='blender')
    await client.connect(url=server.url)
    session = client.session_task
    call = asyncio.create_task(client.call_tool('block', {}))
    await server.block_started()
    call.cancel()
    try:
        await call
        raise AssertionError('call finished')
    except asyncio.CancelledError:
        pass
    assert call.cancelled() and client.session_task is session
    await ok(client, '1')
    await client.disconnect()
    # Cancelled while reconnecting to a machine that does not answer.
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(64)
        client = C.MCPClient(server_name='blender')
        client.connect_kwargs = {
            'url': f'http://127.0.0.1:{listener.getsockname()[1]}/mcp',
            'headers': None,
            'auth': None,
            'tether': None,
        }
        call = asyncio.create_task(client.call_tool('ok', {'x': '2'}))
        await asyncio.sleep(0.8)
        call.cancel()
        try:
            await call
            raise AssertionError('call finished')
        except asyncio.CancelledError:
            pass
        assert call.cancelled()
        await client.disconnect()


class FakeSession:
    def __init__(self, error):
        self.error = error

    async def call_tool(self, *args, **kwargs):
        raise self.error


async def case_u_classifier(mode):
    def fake(error, tether=None):
        client = C.MCPClient(server_name='blender')
        client.connect_kwargs = {'url': 'http://10.0.0.9:8000/mcp', 'headers': None, 'auth': None, 'tether': tether}
        client.client = FakeSession(error)
        return client

    cancelled = BaseExceptionGroup('unhandled errors in a TaskGroup', [asyncio.CancelledError()])
    try:
        await fake(cancelled).call_tool('ok', {})
        raise AssertionError('no exception')
    except BaseExceptionGroup as e:
        assert e is cancelled  # never swallowed or converted
    nested = ExceptionGroup('outer', [ExceptionGroup('inner', [httpx2.ReadTimeout('')])])
    await expect(fake(nested).call_tool('ok', {}), C.MCPServerNotAnswering, '10.0.0.9:8000', 'the wait timed out')
    for answered in (MCPError(-32602, 'Unknown tool: ok'), MCPError(-32000, 'the server says busy')):
        _, _, e = await expect(fake(answered).call_tool('ok', {}), MCPError)
        assert e is answered  # an error the server sent stays as it is
    tether = {'user_id': 'u', 'device_id': 'd', 'service': 's', 'transport': 't'}
    _, _, e = await expect(fake(nested, tether).call_tool('ok', {}), ExceptionGroup)
    assert e is nested  # tether servers are unchanged
    assert C.transport_failure(MCPError(-32000, 'SSE stream ended without a response')) == 'the response stream ended'
    assert C.transport_failure(ExceptionGroup('g', [MCPError(-32001, "Request 'initialize' timed out")])) == (
        'the wait timed out'
    )
    assert C.transport_failure(ValueError('x')) is None


async def run_all():
    loop = asyncio.get_running_loop()
    print(f'  loop: {type(loop).__module__}.{type(loop).__name__}')
    failures = 0

    async def run(label, fn, *args):
        nonlocal failures
        started = time.monotonic()
        try:
            await fn(*args)
            print(f'    PASS {label} ({time.monotonic() - started:.1f} s)')
        except BaseException as e:  # noqa: BLE001
            failures += 1
            print(f'    FAIL {label}: {type(e).__name__}: {e}')

    await run('(u) classifier, cancel groups, answered errors, tether', case_u_classifier, None)
    for mode in ('auto', 'legacy'):
        setup(mode)
        print(f'  client mode: {mode}')
        await run('(a) nothing listening', case_a_nothing_listening, mode)
        await run('(b) listener accepts, never answers', case_b_silent_listener, mode)
        server = await Server(free_port()).start()
        try:
            await run('(c) tool blocks forever, short read timeout', case_c_blocking_tool, mode, server)
            await run('(f) tool-level error keeps its text', case_f_tool_error, mode, server)
            await run('(g) cancel during a call / a reconnect', case_g_cancel, mode, server)
            await run('(h) machine frozen (SIGSTOP) mid-session, then back', case_h_frozen_server, mode, server)
            await run('(d)+(e) killed mid-call, down, back -> works', case_d_e_killed_and_back, mode, server)
        finally:
            server.kill()
    await asyncio.sleep(0.2)
    print(f'  dropped sessions still ending in the background: {len(C._dropped_sessions)}')
    return failures


def main():
    print(f'client module: {C.__file__}')
    loops = sys.argv[1:] or ['asyncio', 'uvloop']
    failures = 0
    for name_ in loops:
        print(f'== event loop: {name_}')
        factory = uvloop.new_event_loop if name_ == 'uvloop' else asyncio.new_event_loop
        with asyncio.Runner(loop_factory=factory) as runner:
            failures += runner.run(run_all())
    print('== messages the model sees:')
    for key, text in MESSAGES.items():
        print(f'  [{key}]\n    {text}')
    print(f'== {"ALL PASSED" if not failures else f"{failures} FAILED"}')
    sys.exit(1 if failures else 0)


if __name__ == '__main__':
    main()
