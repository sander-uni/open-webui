"""fork (MCP clear errors): a minimal MCP server over streamable HTTP for test_mcp_clear_errors.py.
Usage: python mcp_test_server.py PORT MARKER_DIR"""

import pathlib
import sys

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import REQUEST_TIMEOUT

port, marker_dir = int(sys.argv[1]), pathlib.Path(sys.argv[2])
server = MCPServer('test')


@server.tool()
def ok(x: str) -> str:
    return f'ok {x}'


@server.tool()
async def block() -> str:
    (marker_dir / 'block-started').touch()
    await anyio.sleep(3600)
    return 'never'


@server.tool()
def fail() -> str:
    raise ToolError('the tool says no')


@server.tool()
async def slow(seconds: float) -> str:
    await anyio.sleep(seconds)
    return f'slow {seconds}'


@server.tool()
def backend_timeout() -> str:
    # A JSON-RPC error the server sends with the standard timeout code (its backend timed out).
    raise MCPError(code=REQUEST_TIMEOUT, message='the render backend timed out after 30 s')


server.run('streamable-http', host='127.0.0.1', port=port)
