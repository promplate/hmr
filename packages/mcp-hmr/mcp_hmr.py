import sys
from asyncio import TaskGroup, gather
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from importlib import import_module
from importlib.machinery import ModuleSpec
from importlib.util import find_spec, module_from_spec
from inspect import signature
from logging import getLogger
from pathlib import Path
from weakref import WeakSet

__version__ = "0.0.3.5"

__all__ = "mcp_server", "run_with_hmr"


def _notifier(app):
    server = app._mcp_server  # noqa: SLF001
    if hasattr(app, "notify_tools_changed"):  # FastMCP 4.2.5+
        publisher = app
    else:
        # Older stdio runners override FastMCP's defaults to advertise only tool changes.
        initialize = server.create_initialization_options

        def advertise(notification_options=None, *args, **kwargs):  # noqa: ARG001
            return initialize(None, *args, **kwargs)

        server.create_initialization_options = advertise
        publisher = None
        if hasattr(server, "add_request_handler"):  # Early FastMCP 4 lacks a listen handler.
            from mcp.server.mcpserver import Context  # type: ignore
            from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler  # type: ignore
            from mcp.types import SubscriptionsListenRequestParams  # type: ignore

            bus = InMemorySubscriptionBus()
            server.add_request_handler("subscriptions/listen", SubscriptionsListenRequestParams, ListenHandler(bus))
            publisher = Context(subscriptions=bus)

    connections = WeakSet()
    if hasattr(server, "add_notification_handler"):  # mcp 2.x
        from mcp.types import NotificationParams

        async def initialized(ctx, _params):
            # On mcp 2.x the session expires after each request, but the connection survives it.
            connections.add(ctx.session._connection)  # noqa: SLF001

        server.add_notification_handler("notifications/initialized", NotificationParams, initialized)
    else:
        handle = server._handle_message  # noqa: SLF001

        async def track(message, session, *args, **kwargs):
            connections.add(session)
            return await handle(message, session, *args, **kwargs)

        server._handle_message = track  # noqa: SLF001

    async def send(connection):
        await connection.send_tool_list_changed()
        await connection.send_resource_list_changed()
        await connection.send_prompt_list_changed()

    async def notify():
        if publisher is not None:
            try:
                await gather(publisher.notify_tools_changed(), publisher.notify_resources_changed(), publisher.notify_prompts_changed())
            except Exception:
                getLogger(__name__).exception("Failed to notify MCP subscribers")
        await gather(*(send(c) for c in connections), return_exceptions=True)

    return notify


def _proxy():
    from fastmcp import FastMCP, server

    if create_proxy := getattr(server, "create_proxy", None):  # FastMCP 3+
        from fastmcp.server.providers import AggregateProvider, FastMCPProvider  # type: ignore

        slot = AggregateProvider()
        base = FastMCP("proxy", providers=[slot])  # type: ignore

        def update(app):
            # Each proxy owns its metadata cache. Let FastMCP negotiate the protocol for each request.
            slot.providers[:] = [FastMCPProvider(create_proxy(app))]

    else:
        from fastmcp.server.proxy import FastMCPProxy, ProxyClient

        client = ProxyClient(FastMCP("empty"))
        base = FastMCPProxy(name="proxy", client_factory=lambda: client.new(), include_fastmcp_meta=False)

        def update(app):
            nonlocal client
            client = ProxyClient(app)

    return base, update


@asynccontextmanager
async def mcp_server(target: str):
    from reactivity.hmr import fs
    from reactivity.hmr.core import HMR_CONTEXT, AsyncReloader, ReactiveModule, _loader
    from reactivity.hmr.hooks import call_post_reload_hooks, call_pre_reload_hooks, on_dispose
    from reactivity.primitives import BaseDerived, Derived

    module, attr = target.rsplit(":", 1)
    base_app, update = _proxy()
    notify = _notifier(base_app)

    def refresh():
        update(getattr(source, attr))
        # SDK 1.x may validate a call against the last tools/list before it reaches the proxy.
        getattr(base_app._mcp_server, "_tool_cache", {}).clear()  # noqa: SLF001
        # Newer edits supersede all three notifications, even if a previous send is blocked.
        pending.close()
        pending.callback(tasks.create_task(notify()).cancel)

    class Reloader(AsyncReloader):
        loaded = False
        waiting = False

        def before_retry(self):
            # ReactiveModule has no __delattr__. Remove failed exports after user disposal, keeping HMR signals in sync.
            namespace = source._ReactiveModule__namespace_proxy  # noqa: SLF001
            for name in (attr, "__getattr__"):
                namespace.pop(name, None)
                # Global assignments bypass the proxy until execution completes.
                vars(source).pop(name, None)
            self.waiting = False

        def load(self, files=()):
            with self.error_filter:
                # The failed entry has no active effect, so propagate invalidation through its re-exports first.
                affected = set()
                signals = {fs.fs_signals[path] for path in files}
                while signals:
                    signal = signals.pop()
                    affected.add(signal)
                    signals.update(s for s in signal.subscribers - affected if isinstance(s, BaseDerived))
                with HMR_CONTEXT.batch():
                    HMR_CONTEXT.schedule_callbacks(s for s in affected if isinstance(s, Derived))
                if isinstance(source, ReactiveModule):
                    _loader.exec_module(source)
                if self.waiting:  # Syntax errors leave the failed module's namespace untouched.
                    return
                reload_app()
                self.loaded = True
            if not self.loaded and not self.waiting and isinstance(source, ReactiveModule) and source.__file__:
                reload_app.dispose()
                on_dispose(self.before_retry, source.__file__)
                self.waiting = True

        def on_changes(self, files: set[Path]):
            if self.loaded or not isinstance(source, ReactiveModule) or not source.__file__:
                super().on_changes(files)
                return
            if any(path.suffix == ".py" or ((signal := fs.fs_signals.get(path)) and signal.subscribers) for path in files):
                with self.error_filter:
                    call_pre_reload_hooks()
                    self.load(files | {Path(source.__file__).resolve()})
                    call_post_reload_hooks()

    async with AsyncExitStack() as stack:
        reloader = Reloader(".")
        stack.callback(sys.meta_path.remove, sys.meta_path[0])  # AsyncReloader installs a finder but does not remove it.
        reloader.error_filter.exclude_filenames.add(__file__)
        call_pre_reload_hooks()
        if (existing := sys.modules.get(module)) is not None:
            source = existing
        else:
            is_file = Path(module).is_file()  # noqa: ASYNC240
            spec = ModuleSpec(module, _loader, origin=module) if is_file else find_spec(module)
            if spec and spec.loader is _loader and module not in sys.modules:
                # Keep the reactive module and its disposal hooks even when the first import fails.
                sys.modules[module] = source = module_from_spec(spec)
                parent, _, child = module.rpartition(".")
                if parent and not is_file:
                    setattr(sys.modules[parent], child, source)
            else:
                source = import_module(module)

        tasks = await stack.enter_async_context(TaskGroup())
        pending = stack.enter_context(ExitStack())
        reload_app = stack.enter_context(HMR_CONTEXT.effect(refresh, call_immediately=False))
        reloader.load()
        call_post_reload_hooks()
        tasks.create_task(reloader.start_watching())
        stack.callback(reloader.stop_watching)
        yield base_app


async def run_with_hmr(target: str, log_level: str | None = None, transport="stdio", **kwargs):
    async with mcp_server(target) as mcp:
        match transport:
            case "stdio":
                # FastMCP 2.12 lacks log_level on stdio and json_response on HTTP.
                options = {"log_level": log_level} if "log_level" in signature(mcp.run_stdio_async).parameters else {}
                await mcp.run_stdio_async(show_banner=False, **options)
            case "http" | "streamable-http":
                if "json_response" not in signature(mcp.run_http_async).parameters:
                    kwargs.pop("json_response", None)
                await mcp.run_http_async(log_level=log_level, **kwargs)
            case "sse":
                # for older FastMCP versions
                if hasattr(mcp, "run_sse_async"):
                    await mcp.run_sse_async(log_level=log_level, **kwargs)  # type: ignore
                else:
                    await mcp.run_http_async(transport="sse", log_level=log_level, **kwargs)
            case _:
                await mcp.run_async(transport, log_level=log_level, **kwargs)  # type: ignore


def cli(argv: list[str] = sys.argv[1:]):
    from argparse import SUPPRESS, ArgumentParser

    parser = ArgumentParser("mcp-hmr", description="Hot Reloading for MCP Servers • Automatically reload on code changes")
    if sys.version_info >= (3, 14):
        parser.suggest_on_error = True
    parser.add_argument("target", help="The import path of the FastMCP instance. Supports module:attr and path:attr")
    parser.add_argument("-t", "--transport", choices=["stdio", "http", "sse", "streamable-http"], default="stdio", help="Transport protocol to use (default: stdio)")
    parser.add_argument("-l", "--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"], type=str.upper, default=None)
    parser.add_argument("--host", default="localhost", help="Host to bind to for http/sse transports (default: localhost)")
    parser.add_argument("--port", type=int, default=None, help="Port to bind to for http/sse transports (default: 8000)")
    parser.add_argument("--path", default=None, help="Route path for the server (default: /mcp for http, /sse for sse)")
    parser.add_argument("--stateless", action="store_true", help="Shortcut for `stateless_http=True` and `json_response=True`")
    parser.add_argument("--no-cors", action="store_true", help="Disable CORS (the default is to enable CORS for all origins)")
    parser.add_argument("--version", action="version", version=f"mcp-hmr {__version__}", help=SUPPRESS)

    if not argv:
        parser.print_help()
        return

    args = parser.parse_args(argv)

    target: str = args.target

    if ":" not in target[1:-1]:
        parser.exit(1, f"The target argument must be in the format 'module:attr' (e.g. 'main:app') or 'path:attr' (e.g. './path/to/main.py:app'). Got: '{target}'")

    kwargs = args.__dict__

    if kwargs.pop("stateless"):
        if args.transport != "http":
            parser.exit(1, "--stateless can only be used with the http transport.")
        args.json_response = True
        args.stateless_http = True

    if kwargs.pop("no_cors"):
        if args.transport != "http":
            parser.exit(1, "--no-cors can only be used with the http transport.")
    elif args.transport == "http":
        from starlette.middleware import Middleware, cors

        args.middleware = [Middleware(cors.CORSMiddleware, allow_origins="*", allow_methods="*", allow_headers="*", expose_headers="*")]

    if args.transport != "stdio":
        args.uvicorn_config = {"timeout_graceful_shutdown": 1e-100}  # align with upstream behavior but prevent error messages when no clients are connected

    from asyncio import run

    if (cwd := str(Path.cwd())) not in sys.path:
        sys.path.append(cwd)

    if (file := Path(module_or_path := target[: target.rindex(":")])).is_file():
        sys.path.insert(0, str(file.parent))
    else:
        if "." in module_or_path:  # find_spec may cause implicit imports of parent packages
            from reactivity.hmr.core import patch_meta_path

            patch_meta_path()

        if find_spec(module_or_path) is None:
            parser.exit(1, f"The target '{module_or_path}' not found. Please provide a valid module name or a file path.")

    try:  # noqa: SIM105
        run(run_with_hmr(**kwargs))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
