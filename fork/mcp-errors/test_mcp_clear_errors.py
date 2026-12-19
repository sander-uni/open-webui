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


def sessions_of(client):
    """The session tasks of this MCPClient that are still alive."""
    alive = []
    for task in asyncio.all_tasks():
        coro = task.get_coro()
        frame = getattr(coro, 'cr_frame', None)
        if not task.done() and getattr(coro, '__qualname__', '') == 'MCPClient.run_session' and frame is not None:
            if frame.f_locals.get('self') is client:
                alive.append(task)
    return alive


async def settle(predicate, seconds=3.0):
    for _ in range(int(seconds / 0.05)):
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


async def case_i_sibling_call(mode, server):
    """r1 finding 1: a call that gets no answer must not take a sibling call on the same session down with it."""
    saved = C.create_httpx_client, C.AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER
    if mode == 'auto':
        # The auto-mode session reads JSON responses, where an httpx read timeout ends the whole session (SDK
        # behaviour); A's answer is lost through the SDK's own per-call timeout instead.
        C.create_httpx_client = lambda headers=None, auth=None: _original_httpx_client(headers, auth)
        C.AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER = 1.5
        b_after, observed = 1.0, 'the wait timed out'
    else:
        b_after, observed = 1.5, 'the response stream ended'  # A's SSE stream ends at the 2 s read timeout
    try:
        client = C.MCPClient(server_name='blender')
        await client.connect(url=server.url)
        old = client.session_task
        (server.markers / 'block-started').unlink(missing_ok=True)
        a = asyncio.create_task(client.call_tool('block', {}))
        await server.block_started()
        await asyncio.sleep(b_after)
        b = asyncio.create_task(client.call_tool('slow', {'seconds': 1.0}))
        await expect(a, C.MCPServerNotAnswering, 'stopped answering during this call', observed)
        assert not b.done(), 'B ended before A failed: the calls did not overlap'
        result = await b
        assert result == [{'type': 'text', 'text': 'slow 1.0'}], result
        await ok(client, '3')
        assert client.session_task is not old, 'the third call reused the retired session'
        assert await settle(old.done), 'the retired session is still alive after its last call settled'
        await client.disconnect()
    finally:
        C.create_httpx_client, C.AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER = saved


async def case_j_call_while_unwinding(mode, server):
    """r1 finding 2: a call arriving while the old session unwinds reconnects; it never gets the SDK's RuntimeError
    ("Client must be used within an async context manager") nor a "stopped answering" for a call never sent.
    Two held windows: inside the run_session teardown after Client.__aexit__ failed (the dispatcher is closed, the
    SDK session still set), and after a clean Client.__aexit__ (the SDK session cleared)."""
    problems = []
    for window in ('http client close', 'clean Client exit'):
        reached, release, held = asyncio.Event(), asyncio.Event(), []

        async def hold():
            if not held:  # only the first session's teardown is held
                held.append(True)
                reached.set()
                await release.wait()

        class HeldHttp(httpx2.AsyncClient):
            async def __aexit__(self, *exc):
                if window == 'http client close':
                    await hold()
                return await super().__aexit__(*exc)

        class HeldClient(_original_client):
            async def __aexit__(self, *exc):
                try:
                    return await super().__aexit__(*exc)
                finally:
                    if window == 'clean Client exit':
                        self._session = None  # the state a clean exit leaves
                        await hold()

        saved = C.create_httpx_client, C.Client
        C.create_httpx_client = lambda headers=None, auth=None: HeldHttp(
            headers=headers, auth=auth, timeout=httpx2.Timeout(5, read=READ)
        )
        C.Client = functools.partial(HeldClient, mode='legacy') if mode == 'legacy' else HeldClient
        client = C.MCPClient(server_name='blender')
        try:
            await client.connect(url=server.url)
            await ok(client, '1')
            old = client.session_task
            old.cancel()  # the session ends by itself (the SDK cancels the task that opened it when its transport fails)
            await asyncio.wait_for(reached.wait(), 5)
            try:
                await ok(client, '2')
            except Exception as e:
                problems.append(f'[{window}] {type(e).__name__}: {e}')
            else:
                assert client.session_task is not old
        finally:
            release.set()
            C.create_httpx_client, C.Client = saved
        await client.disconnect()
    assert not problems, ' | '.join(problems)


async def case_k_single_flight(mode, server):
    """r1 finding 3: concurrent calls that find no session share one connect (and its failure)."""
    client = C.MCPClient(server_name='blender')
    await client.connect(url=server.url)
    await client.close_session()  # the session is gone, connect_kwargs stay
    results = await asyncio.gather(*(client.call_tool('ok', {'x': str(i)}) for i in range(5)))
    assert results == [[{'type': 'text', 'text': f'ok {i}'}] for i in range(5)], results
    alive = sessions_of(client)
    assert alive == [client.session_task], f'{len(alive)} session tasks alive after 5 concurrent reconnects'
    await client.disconnect()
    assert await settle(lambda: not sessions_of(client)), sessions_of(client)
    # A server that does not answer the handshake: the concurrent calls share one wait, not one each in turn.
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(64)
        client = C.MCPClient(server_name='blender')
        url = f'http://127.0.0.1:{listener.getsockname()[1]}/mcp'
        client.connect_kwargs = {'url': url, 'headers': None, 'auth': None, 'tether': None}
        calls = [
            expect(client.call_tool('ok', {'x': str(i)}), C.MCPServerNotAnswering, 'did not answer the MCP handshake')
            for i in range(3)
        ]
        for _, elapsed, _ in await asyncio.gather(*calls):
            assert elapsed < READ + INIT + 1, f'a call waited {elapsed:.1f} s (handshakes one after another?)'
        assert await settle(lambda: not sessions_of(client)), sessions_of(client)
        await client.disconnect()


async def case_l_cancelled_connect(mode, server):
    """r1 finding 3: a cancelled connect closes only the session it started, not one another caller built."""
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(64)
        client = C.MCPClient(server_name='blender')
        a = asyncio.create_task(client.connect(url=f'http://127.0.0.1:{listener.getsockname()[1]}/mcp'))
        assert await settle(lambda: client.session_task is not None), 'connect A did not start its session'
        await client.connect(url=server.url)
        b = client.session_task
        a.cancel()
        try:
            await a
            raise AssertionError('connect A finished')
        except asyncio.CancelledError:
            pass
        assert client.session_task is b and not b.done() and client.client is not None, 'B was closed by A'
        await ok(client, '1')
        assert client.session_task is b
        await client.disconnect()
        assert await settle(lambda: not sessions_of(client)), sessions_of(client)


async def case_m_disconnect_ends_all(mode, server):
    """r1 finding 3 / invariant: disconnect() ends every session this client started, also replaced ones."""
    saved = C.create_httpx_client
    # The SDK's own read timeout: the call in flight must not end the replaced session by itself here.
    C.create_httpx_client = lambda headers=None, auth=None: _original_httpx_client(headers, auth)
    try:
        await _disconnect_ends_all(server)
    finally:
        C.create_httpx_client = saved


async def _disconnect_ends_all(server):
    client = C.MCPClient(server_name='blender')
    await client.connect(url=server.url)
    first = client.session_task
    (server.markers / 'block-started').unlink(missing_ok=True)
    call = asyncio.create_task(client.call_tool('block', {}))  # a call in flight on the first session
    await server.block_started()
    await client.connect(url=server.url)  # a second chat-start connect replaces the first session
    assert client.session_task is not first and not first.done()
    await ok(client, '1')
    await client.disconnect()
    assert await settle(lambda: not sessions_of(client)), f'{len(sessions_of(client))} session tasks alive'
    assert await settle(call.done), 'the call on the replaced session is still waiting'
    call.cancel()


async def case_n_server_timeout_error(mode, server):
    """r1 finding 4: a JSON-RPC error the server sends with code REQUEST_TIMEOUT keeps its text and the session."""
    client = C.MCPClient(server_name='blender')
    await client.connect(url=server.url)
    session = client.session_task
    text, _, e = await expect(client.call_tool('backend_timeout', {}), MCPError, 'the render backend timed out')
    assert 'MCP server' not in text and e.error.code == -32001, text
    assert client.session_task is session, 'the session was dropped'
    await ok(client, '1')
    assert client.session_task is session
    await client.disconnect()


def count_connects(client):
    """The start times of every connect attempt a tool call makes on this MCPClient."""
    attempts, connect = [], client.connect

    async def counted(**kwargs):
        attempts.append(time.monotonic())
        return await connect(**kwargs)

    client.connect = counted
    return attempts


class Gate:
    """A TCP front for the test server: frozen (accepts connections, never answers) until opened, then it forwards
    every NEW connection to the server; connections accepted while frozen stay unanswered."""

    def __init__(self, target_port):
        self.target_port, self.open, self.done, self.tcp = target_port, False, asyncio.Event(), None

    async def start(self):
        self.tcp = await asyncio.start_server(self.handle, '127.0.0.1', 0)
        self.port = self.tcp.sockets[0].getsockname()[1]
        return self

    async def handle(self, reader, writer):
        try:
            if not self.open:
                await self.done.wait()
                return
            up_reader, up_writer = await asyncio.open_connection('127.0.0.1', self.target_port)

            async def pipe(src, dst):
                try:
                    while data := await src.read(65536):
                        dst.write(data)
                        await dst.drain()
                except Exception:  # noqa: BLE001 - either side went away
                    pass
                finally:
                    dst.close()

            await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))
        finally:
            writer.close()

    async def stop(self):
        self.done.set()
        self.tcp.close()


async def case_o_waiters_share_failure(mode):
    """r2 finding 1: calls that join a running reconnect share THAT attempt's failure (one handshake wait, one
    connect); a call that starts after it failed makes a fresh attempt."""
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(64)
        client = C.MCPClient(server_name='blender')
        url = f'http://127.0.0.1:{listener.getsockname()[1]}/mcp'
        client.connect_kwargs = {'url': url, 'headers': None, 'auth': None, 'tether': None}
        attempts = count_connects(client)
        first = time.monotonic()
        calls = []
        for i in range(3):
            call = client.call_tool('ok', {'x': str(i)})
            calls.append(asyncio.create_task(expect(call, C.MCPServerNotAnswering, 'did not answer the MCP handshake')))
            await asyncio.sleep(0.2)
        results = await asyncio.gather(*calls)
        total = time.monotonic() - first
        one = results[0][1]  # the first call's own wait = one handshake attempt
        causes = {id(e.__cause__) for _, _, e in results}
        print(f'      3 calls: {len(attempts)} connect(s), one attempt {one:.1f} s, all done after {total:.1f} s')
        assert len(attempts) == 1, f'{len(attempts)} connect attempts for 3 overlapping calls'
        assert len(causes) == 1, 'the calls did not share one failure'
        assert total < 1.5 * one, f'3 overlapping calls took {total:.1f} s, one attempt takes {one:.1f} s'
        # A call that starts after the attempt failed does not get that stale failure: it makes its own attempt.
        _, elapsed, e = await expect(client.call_tool('ok', {'x': '3'}), C.MCPServerNotAnswering, 'did not answer')
        assert len(attempts) == 2 and e.__cause__ is not results[0][2].__cause__, len(attempts)
        assert elapsed > 0.5 * one, f'the fourth call failed after {elapsed:.1f} s (a stale failure?)'
        await client.disconnect()
        assert await settle(lambda: not sessions_of(client)), sessions_of(client)


async def case_p_cancelled_attempt(mode, server):
    """r2 finding 1: the caller running the attempt is stopped mid-handshake while another waits: the waiter makes its
    own attempt (no stale failure, also not an earlier attempt's) and gets its result once the server answers."""
    gate = await Gate(server.port).start()
    try:
        client = C.MCPClient(server_name='blender')
        url = f'http://127.0.0.1:{gate.port}/mcp'
        client.connect_kwargs = {'url': url, 'headers': None, 'auth': None, 'tether': None}
        attempts = count_connects(client)
        # An earlier attempt failed (its failure is stored for its own waiters only).
        await expect(client.call_tool('ok', {'x': '0'}), C.MCPServerNotAnswering, 'did not answer the MCP handshake')
        runner = asyncio.create_task(client.call_tool('ok', {'x': '1'}))
        await asyncio.sleep(0.2)
        waiter = asyncio.create_task(client.call_tool('ok', {'x': '2'}))
        await asyncio.sleep(0.3)
        assert len(attempts) == 2 and not runner.done() and not waiter.done(), len(attempts)
        runner.cancel()
        gate.open = True  # the server answers from now on (no task runs between these two lines)
        try:
            await runner
            raise AssertionError('the cancelled call finished')
        except asyncio.CancelledError:
            pass
        result = await waiter
        assert result == [{'type': 'text', 'text': 'ok 2'}], result
        assert len(attempts) == 3, f'{len(attempts)} connect attempts'
        await ok(client, '3')
        await client.disconnect()
        assert await settle(lambda: not sessions_of(client)), sessions_of(client)
    finally:
        await gate.stop()


async def case_q_replaced_session_owner(mode, server):
    """r2 finding 2: a call is counted on the session whose client it uses. A runs on S; a second connect() starts
    (its handshake held, so S's client stays published); B starts on S's client; A settles first: B still gets its
    result, and disconnect() ends every session."""
    reached, release, hold = asyncio.Event(), asyncio.Event(), []

    class HeldClient(_original_client):
        async def __aenter__(self):
            if hold:
                reached.set()
                await release.wait()
            return await super().__aenter__()

    saved = C.Client
    C.Client = functools.partial(HeldClient, mode='legacy') if mode == 'legacy' else HeldClient
    try:
        client = C.MCPClient(server_name='blender')
        await client.connect(url=server.url)
        s, s_client = client.session_task, client.client
        a = asyncio.create_task(client.call_tool('slow', {'seconds': 0.8}))
        await asyncio.sleep(0.1)
        hold.append(True)
        second = asyncio.create_task(client.connect(url=server.url))
        await asyncio.wait_for(reached.wait(), 5)
        assert client.session_task is not s and client.client is s_client, 'the second connect did not start'
        b = asyncio.create_task(client.call_tool('slow', {'seconds': 1.5}))
        await asyncio.sleep(0.1)
        result = await a
        assert result == [{'type': 'text', 'text': 'slow 0.8'}], result
        assert not b.done(), 'B ended before A settled: the calls did not overlap'
        await asyncio.sleep(0.1)  # S would be ending now if B were not counted on it
        assert not s.done(), 'S was ended with B in flight on it'
        release.set()
        await second
        result = await b
        assert result == [{'type': 'text', 'text': 'slow 1.5'}], result
        await ok(client, '1')
        assert await settle(s.done), 'S still alive after its last call settled and it was replaced'
        await client.disconnect()
        assert await settle(lambda: not sessions_of(client)), f'{len(sessions_of(client))} session tasks alive'
    finally:
        release.set()
        C.Client = saved


async def case_r_failed_replacement_connect(mode, server):
    """r3 finding 1: a second connect() that fails closes only its own session: S1 stays the published one, a call
    runs on S1 without a reconnect, and disconnect() unpublishes S1 at once and ends every session."""
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(64)
        client = C.MCPClient(server_name='blender')
        await client.connect(url=server.url)
        s1, s1_client = client.session_task, client.client
        assert s1_client is not None and client._client_task is s1
        try:
            await client.connect(url=f'http://127.0.0.1:{listener.getsockname()[1]}/mcp')  # never answers
            raise AssertionError('the second connect succeeded')
        except Exception as e:  # noqa: BLE001 - chat-start wording is unchanged, only the bookkeeping is tested
            assert not isinstance(e, AssertionError), e
        assert client.client is s1_client and client._client_task is s1, 'the failed connect unpublished S1'
        assert not s1.done(), 'S1 was ended'
        attempts = count_connects(client)
        await ok(client, '1')
        assert client._client_task is s1 and client.client is s1_client, 'the call did not run on S1'
        assert not attempts, f'{len(attempts)} connect attempts (a needless reconnect)'
        assert not s1.done(), 'S1 was ended after the call settled'
        await client.disconnect()
        assert client.client is None and client._client_task is None, 'disconnect() left a client published'
        assert await settle(lambda: not sessions_of(client)), f'{len(sessions_of(client))} session tasks alive'


async def case_v_mixed_group(mode):
    """r1 finding 5: a group with a non-Exception leaf is never a transport failure."""
    for leaf in (asyncio.CancelledError(), KeyboardInterrupt(), SystemExit(0)):
        group = BaseExceptionGroup('g', [httpx2.ReadTimeout(''), BaseExceptionGroup('h', [OSError('x'), leaf])])
        got = C.transport_failure(group)
        assert got is None, f'{type(leaf).__name__} in the group: {got!r}'
    assert C.transport_failure(MCPError(-32001, "Request 'tools/call' timed out")) == 'the wait timed out'
    assert C.transport_failure(MCPError(-32001, 'Request \'it\\\'s\' timed out')) == 'the wait timed out'
    assert C.transport_failure(MCPError(-32001, 'the render backend timed out after 30 s')) is None
    assert C.transport_failure(MCPError(-32001, "Request 'x' timed out, retry later")) is None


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


async def case_w_session_lost_before_turn(mode):
    """audit 12-19 (Gemini): the reconnect succeeded, but a concurrent failed call retired that session before this
    call got its turn: the plain message, never the raw 'MCP client is not connected.'"""
    client = C.MCPClient(server_name='blender')
    client.connect_kwargs = {'url': 'http://10.0.0.9:8000/mcp', 'headers': None, 'auth': None, 'tether': None}

    async def reconnect_then_lost():
        client.client = None  # published, then retired by the other call before this one resumed

    client.reconnect = reconnect_then_lost
    await expect(client.call_tool('ok', {}), C.MCPServerNotAnswering, '10.0.0.9:8000', 'was not sent to the server')


async def case_x_handshake_detail_kept(mode):
    """audit 12-19 (Sol): a handshake the server rejects keeps its detail (up to 2000 characters, not 300)."""
    client = C.MCPClient(server_name='blender')
    client.connect_kwargs = {'url': 'http://10.0.0.9:8000/mcp', 'headers': None, 'auth': None, 'tether': None}
    detail = 'x' * 1500 + ' END'

    async def rejected():
        raise MCPError(-32602, detail)

    client.reconnect = rejected
    await expect(client.call_tool('ok', {}), C.MCPServerNotAnswering, 'handshake failed', ' END')


async def case_y_step_meta(mode):
    """audit r2: the call's model step (MCP_TOOL_STEP) reaches the server as _meta['openwebui/step']; none without."""
    seen = []

    class Result:
        def model_dump(self, **_kw):
            return {'content': []}

    class Recording:
        async def call_tool(self, name, args, **kwargs):
            seen.append(kwargs.get('meta'))
            return Result()

    client = C.MCPClient(server_name='blender')
    client.connect_kwargs = {'url': 'http://10.0.0.9:8000/mcp', 'headers': None, 'auth': None, 'tether': None}
    client.client = Recording()
    tok = C.MCP_TOOL_STEP.set('step_abc')
    try:
        await client.call_tool_raw('ok', {})
    finally:
        C.MCP_TOOL_STEP.reset(tok)
    await client.call_tool_raw('ok', {})
    assert seen == [{'openwebui/step': 'step_abc'}, None], seen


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
    await run('(v) r1-5 group with a non-Exception leaf; SDK timeout wording only', case_v_mixed_group, None)
    await run('(w) audit: session lost before the call\'s turn', case_w_session_lost_before_turn, None)
    await run('(x) audit: handshake rejection keeps its detail', case_x_handshake_detail_kept, None)
    await run('(y) audit r2: the model step reaches the server as _meta', case_y_step_meta, None)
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
            await run('(i) r1-1 a failed call leaves a sibling call alone', case_i_sibling_call, mode, server)
            await run('(j) r1-2 a call while the old session unwinds', case_j_call_while_unwinding, mode, server)
            await run('(k) r1-3 concurrent reconnects share one connect', case_k_single_flight, mode, server)
            await run('(l) r1-3 a cancelled connect keeps the other session', case_l_cancelled_connect, mode, server)
            await run('(m) r1-3 disconnect ends every session', case_m_disconnect_ends_all, mode, server)
            await run('(n) r1-4 server-sent REQUEST_TIMEOUT keeps text+session', case_n_server_timeout_error, mode, server)
            await run('(o) r2-1 waiters share the running attempt\'s failure', case_o_waiters_share_failure, mode)
            await run('(p) r2-1 a cancelled attempt: the waiter tries again', case_p_cancelled_attempt, mode, server)
            await run('(q) r2-2 a call counts on its own session', case_q_replaced_session_owner, mode, server)
            await run('(r) r3-1 a failed second connect keeps S1 published', case_r_failed_replacement_connect, mode, server)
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
