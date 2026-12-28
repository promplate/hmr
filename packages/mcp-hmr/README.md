# mcp-hmr

[![PyPI - Version](https://img.shields.io/pypi/v/mcp-hmr)](https://pypi.org/project/mcp-hmr/)
[![PyPI - Downloads](https://img.shields.io/pypi/dw/mcp-hmr)](https://pepy.tech/projects/mcp-hmr)

[Hot Module Reloading](https://pyth-on-line.promplate.dev/hmr) for MCP servers. Edit tools, resources, templates and prompts without restarting the server or reconnecting your client.

Install `mcp-hmr` in the same environment as your server. It pulls in [FastMCP](https://github.com/PrefectHQ/fastmcp) to proxy both FastMCP and [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) servers. Your server can keep its existing imports.

Use FastMCP 2.12+ or 3.x with SDK 1.x and FastMCP 4.x with SDK 2.x. Compatible servers such as [`mcp_use.MCPServer`](https://github.com/mcp-use/mcp-use/tree/main/libraries/python) also work.

```sh
uv add --dev mcp-hmr
```

> [!WARNING]
> Use this for local development. The outer server exposes your tools without the target's HTTP auth or custom routes. Configure access control on the outer app before exposing it to a network.

## CLI Usage

From your project root, use a file path or a module name with the exported server instance.

```sh
mcp-hmr ./path/to/main.py:app
mcp-hmr main:app
```

Only files under the current working directory are watched. Installed packages outside it can still be served.

### Options

The options are aligned with those of [`fastmcp run`](https://gofastmcp.com/patterns/cli#fastmcp-run), providing a familiar interface if you're already using FastMCP.

```sh
mcp-hmr --help
```

| Option               | Description                                                   | Default                       |
| -------------------- | ------------------------------------------------------------- | ----------------------------- |
| `--transport` / `-t` | Transport protocol: `stdio`, `sse`, `http`, `streamable-http` | `stdio`                       |
| `--log-level` / `-l` | Log level: `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`    | -                             |
| `--host`             | Host to bind to for HTTP/SSE transports                       | `localhost`                   |
| `--port`             | Port to bind to for HTTP/SSE transports                       | `8000`                        |
| `--path`             | Route path for the server                                     | `/mcp` (http) or `/sse` (sse) |
| `--stateless`        | Stateless HTTP with JSON responses where supported            | `False`                       |
| `--no-cors`          | Disable permissive CORS on HTTP                               | `False`                       |

> [!NOTE]
> The CLI enables permissive CORS for local HTTP development. Pass `--no-cors` to disable it. Programmatic callers can pass `middleware` to `run_with_hmr()`.

### Examples

Use a custom HTTP host, port and path.

```sh
mcp-hmr main:app -t http --host 127.0.0.1 --port 56789 --path /
```

Enable debug logging.

```sh
mcp-hmr main:app -l DEBUG
```

Use the `streamable-http` alias.

```sh
mcp-hmr main:app -t streamable-http --port 8000
```

## Programmatic API

Use `await mcp_hmr.run_with_hmr("main:app", transport="http")` to run the server directly. To mount it in FastAPI, put the following in a separate file and start it from your project root.

```python
import asyncio

from fastapi import FastAPI
from mcp_hmr import mcp_server
from uvicorn import Config, Server


async def main():
    async with mcp_server("main:app") as mcp:
        mcp_app = mcp.http_app(path="/mcp")
        # Mounted ASGI apps need the parent to start their session manager.
        app = FastAPI(lifespan=mcp_app.router.lifespan_context)
        app.mount("/", mcp_app)
        await Server(Config(app)).serve()


if __name__ == "__main__":
    asyncio.run(main())
```

Let `mcp_server()` import the target. Keep its context open for the whole server lifetime, including any tasks that use it. Run one watcher per process because reloads share a reactive context.

### What reloads

The outer FastMCP server owns the transport, name and instructions. Each save switches the proxy to the updated target while clients stay connected. The target's lifespan follows proxy connections, so keep long-lived resources on the outer app.

If an edit fails before assigning the server, the previous version keeps serving. An error after assignment can leave a partially registered server until the next save. Related files may reload separately. For SDK tools that can finish during a reload, returning a `dict` avoids validating an old instance against a reloaded Pydantic class.

### List Changed Notifications

After a reload, `mcp-hmr` tells clients to refresh tools, resources and prompts. Clients using the initialization handshake receive `list_changed` notifications over their connection. On protocol `2026-07-28`, clients must open a `subscriptions/listen` stream for the lists they cache. FastMCP 4.2.5+ handles this through its own notification API and honors its subscription settings.

If you change a tool's `Mcp-Param-*` header mappings, have your Streamable HTTP client request `tools/list` before calling the tool again. Until then, FastMCP can validate the call against the old schema and return HTTP 400.
