# mcp-hmr

[![PyPI - Version](https://img.shields.io/pypi/v/mcp-hmr)](https://pypi.org/project/mcp-hmr/)
[![PyPI - Downloads](https://img.shields.io/pypi/dw/mcp-hmr)](https://pepy.tech/projects/mcp-hmr)

Provides [Hot Module Reloading](https://pyth-on-line.promplate.dev/hmr) for MCP/FastMCP servers.

It acts as **a drop-in replacement for `mcp run path:app` or `fastmcp run path:app`.** Both [FastMCP](https://github.com/jlowin/fastmcp) (v2.12 and up, through v3 and v4) and the [official python SDK](https://github.com/modelcontextprotocol/python-sdk) (`mcp` 1.x and 2.x) are supported. Compatible libraries like [mcp-use](https://github.com/mcp-use/mcp-use/tree/main/libraries/python) are also supported.

`mcp` 1.x and 2.x are the same distribution and cannot be installed side by side. Neither is a dependency of `mcp-hmr` — install it next to the server you already have, and it adapts to whichever generation is there. With `fastmcp` present it fronts the target with a proxy; without it, the target's registries are swapped into a stable outer server instead.

```sh
pip install mcp-hmr
```

> [!TIP]
>
> Here's the thing: With this package, you don't need to restart your MCP server on every code change. Just save your files, and the server automatically uses the latest code without dropping client connections.

## CLI Usage

If your server instance is named `app` in `./path/to/main.py`, you can run:

```sh
mcp-hmr ./path/to/main.py:app
```

Which will be equivalent to `fastmcp run ./path/to/main.py:app` but with [HMR](https://github.com/promplate/hmr) enabled.

Or using module import format:

```sh
mcp-hmr main:app
```

Now, whenever you save changes to your source code, the server will automatically reload without dropping the connection to the client.

The CLI provides a simple way to get started, but if you need more control, you can also use `mcp_hmr` programmatically.

### Options

The options are aligned with those of [`fastmcp run`](https://gofastmcp.com/patterns/cli#fastmcp-run), providing a familiar interface if you're already using FastMCP.

```sh
mcp-hmr --help
```

The command supports the following options:

| Option               | Description                                                   | Default                       |
| -------------------- | ------------------------------------------------------------- | ----------------------------- |
| `--transport` / `-t` | Transport protocol: `stdio`, `sse`, `http`, `streamable-http` | `stdio`                       |
| `--log-level` / `-l` | Log level: `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`    | -                             |
| `--host`             | Host to bind to for HTTP/SSE transports                       | `localhost`                   |
| `--port`             | Port to bind to for HTTP/SSE transports                       | `8000`                        |
| `--path`             | Route path for the server                                     | `/mcp` (http) or `/sse` (sse) |
| `--stateless`        | Sets `stateless_http=True` and `json_response=True`           | `False`                       |
| `--no-cors`          | Disable CORS for HTTP transport                               | `False`                       |

> [!NOTE]
> HTTP transport uses a permissive CORS policy by default for development convenience.

### Examples

Start with HTTP transport on custom host, port and path:

```sh
mcp-hmr main:app -t http --host 0.0.0.0 --port 56789 --path /
```

Start with debug logging:

```sh
mcp-hmr main:app -l DEBUG
```

Use streamable-http transport:

```sh
mcp-hmr main:app -t streamable-http --port 8000
```

## Programmatic API

For more advanced use cases, you can integrate `mcp_hmr` directly into your existing codebase.
Say you want to serve it from a FastAPI app of your own:

```python
from fastapi import FastAPI
from mcp_hmr import mcp_server
from uvicorn import Config, Server

async with mcp_server("path/to/mcp-server.py:mcp") as mcp:
    # mcp.add_middleware(...)
    mcp_app = mcp.http_app("/mcp")
    app = FastAPI(lifespan=mcp_app.lifespan)  # without inheriting this lifespan, every request fails with "Task group is not initialized"
    app.mount("/", mcp_app)  # mount the auto-reloading MCP server to your FastAPI app
    await Server(Config(app)).serve()
```

This is useful when you want to extend your server with additional features like CORS middleware while maintaining HMR capabilities.

Whichever backend gets picked, the target is reached over MCP or through its registries — never mounted as an ASGI app. So routes it declares with `@custom_route` are not served, and `auth` it declares is not enforced: both belong on the outer app instead, or the tools would be served unauthenticated. A `lifespan` it declares runs only on the proxy backend, and even there it is tied to the proxy's own connection rather than to startup — once per proxied request on fastmcp 3 and 4, once per proxied connection on fastmcp 2. On either swap backend it never runs at all, so it is the wrong place for a connection pool. On an SDK-defined target (`mcp.server.fastmcp.FastMCP` or `MCPServer`), a tool returning a Pydantic model defined in the target module fails if a reload lands while the call is still in flight, since the result is then validated against the freshly reloaded class rather than the one that built it — returning a `dict` sidesteps this. A standalone `fastmcp.FastMCP` target serializes before that check and is unaffected. The `name` and `instructions` it passes to its own constructor don't reach clients either, since the outer server supplies its own. And saving a module and one it imports at nearly the same instant can briefly serve the new module against the old import, since the two reloads land separately — it settles on its own within a reload, and saving either file again resyncs them.

Hot reloading only tracks files under the current working directory. A target resolved from anywhere else — a package installed into `site-packages`, say — still serves fine, but saving it does nothing at all, silently. Start from your project root.

If a reload raises before the server object is even defined, the previous generation keeps serving. But raising *after* it is defined leaves a half-registered server — only what was registered before the raise — since by then the new object is what the target exports. Either way, fixing the module restores everything.

### List Changed Notifications

After each HMR remount, `mcp-hmr` automatically sends `list_changed` notifications for tools, resources, and prompts to connected clients.

This matters because many MCP clients cache the initial lists they receive. Without these notifications, newly added or removed tools/resources/prompts may stay invisible until you fully restart the server.

No extra setup is required when you use the `mcp-hmr` CLI, `mcp_server()`, or `run_with_hmr()`.

> [!NOTE]
>
> Where the session is per-connection (`mcp` 1.x), `mcp-hmr` temporarily patches `ServerSession.__init__` and restores it as soon as the managed session is captured. That SDK exposes no cleaner hook for tracking active sessions. On `mcp` 2.x the session is rebuilt per request, so there is nothing worth capturing: notifications are published on a subscription bus instead, and on the 2026-07-28 wire they only reach clients that opened a `subscriptions/listen` stream. If the patching causes conflicts in your setup, please open an [issue](https://github.com/promplate/hmr/issues/new?labels=mcp-hmr) and share the details.
>
> Without `fastmcp` to proxy with — and always for `MCPServer` targets, since that SDK has neither mount nor proxy — the target's registries are swapped into a stable outer server in Python rather than proxied over MCP. Then only the tool/resource/prompt registries move: extensions, custom routes, middleware, `lifespan` and auth declared on the target never take effect (so configure auth on the outer server, or the tools would be served unauthenticated), and tools you register on the outer server yourself are dropped by the next reload. HTTP transport also gets no CORS there, as neither server's runners take middleware. The outer server is then the SDK's own class rather than a fastmcp one, so the mount example above reads `mcp.streamable_http_app()` — neither `MCPServer` nor mcp 1.x's `FastMCP` has `http_app` or `add_middleware`.

> [!NOTE]
>
> ### Tips for using the programmatic API
>
> 1. Provide the correct target import path `mcp_server("path/to/mcp-server.py:mcp")` / `mcp_server("module.submodule:mcp")`. Test it first with `mcp-hmr <target>`.
> 2. The target module must **not be imported yet** when calling `mcp_server(target)`, or hot-reloading won't work.
> 3. Hot reloading only works within the `async with mcp_server(...) as mcp:` block. Especially caution for cases that code implicitly exit this block like:
>
> ```python
> async with anyio.create_task_group() as tg, mcp_server("path/to/mcp-server.py:mcp") as mcp:
>     tg.start_soon(mcp.run_async)
> ```
>
> Here, `mcp.run_async()` is awaited when the `async with anyio.create_task_group()` block exits, but the `mcp_server` context is already closed. Fix this by swapping the context manager order:
>
> ```python
> async with mcp_server("...") as mcp, create_task_group() as tg:  # note the order
>     tg.start_soon(mcp.run_async)
> ```
>
> Or await the `mcp.run_async()` task within the same block:
>
> ```python
> async with anyio.create_task_group() as tg, mcp_server("...") as mcp:
>     event = anyio.Event()
>
>     @tg.start_soon
>     async def _():
>         await mcp.run_async()
>         event.set()
>
>     await event.wait()
> ```
>
> Of course the simplest approach is `await mcp.run_async()` directly. The task group example above assumes you already have some existing lifespan management that requires running the MCP server within a task group.
>
> 4. Run only one `mcp_server()` per process. Reloading is driven by a single process-wide reactive context, so two live instances interleave their reload batches and one of them can silently stop picking up edits.
