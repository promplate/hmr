import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from importlib import import_module
from importlib.machinery import ModuleSpec
from importlib.util import find_spec, module_from_spec
from pathlib import Path
from typing import Any, Literal
from weakref import WeakSet

__version__ = "0.0.4"

__all__ = "mcp_server", "run_with_hmr"


def _notifier(server, publisher=None):
    """Track handshake clients on this server only. Newer clients opt in with subscriptions/listen."""
    from asyncio import gather

    from mcp.server import NotificationOptions

    # FastMCP 2 and 3 explicitly advertise only tool changes over stdio.
    initialize = server.create_initialization_options

    def advertise(notification_options=None, *args, **kwargs):  # noqa: ARG001
        return initialize(NotificationOptions(tools_changed=True, resources_changed=True, prompts_changed=True), *args, **kwargs)

    server.create_initialization_options = advertise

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
            await publisher.notify_tools_changed()
            await publisher.notify_resources_changed()
            await publisher.notify_prompts_changed()
        # A disconnect during a reload shouldn't delay or interrupt another client.
        await gather(*(send(c) for c in connections), return_exceptions=True)

    return notify


def _fastmcp_notifier(app):
    server = app._mcp_server  # noqa: SLF001
    if hasattr(app, "notify_tools_changed"):  # FastMCP >=4.2.5 owns its subscription bus
        return _notifier(server, app)
    if not hasattr(server, "add_request_handler"):
        return _notifier(server)

    # Earlier FastMCP 4 releases ship with mcp 2.x but don't install its listen handler.
    from mcp.server.mcpserver import Context  # type: ignore
    from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler  # type: ignore
    from mcp.types import SubscriptionsListenRequestParams  # type: ignore

    bus = InMemorySubscriptionBus()
    server.add_request_handler("subscriptions/listen", SubscriptionsListenRequestParams, ListenHandler(bus))
    return _notifier(server, Context(subscriptions=bus))


def _proxy_backend():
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

    return base, update, _fastmcp_notifier(base)


def _backend(app, options):
    # FastMCP supports both SDK server classes. A failed first import must select the same
    # backend as a clean start, even when we don't know the target's type yet.
    if find_spec("fastmcp") is not None:
        return _proxy_backend()

    if options.get("middleware"):
        raise TypeError("SDK runners cannot apply middleware. Mount mcp_server() in an ASGI app or install fastmcp.")

    from mcp import server as sdk

    sdk_server = getattr(sdk, "MCPServer", None)
    if not isinstance(app, (sdk_server or sdk.FastMCP, Exception)):
        raise TypeError(f"Expected an MCP SDK server, got {type(app).__name__}. Install fastmcp to proxy other targets.")

    publisher = None
    base: Any
    if sdk_server:
        from mcp.server.mcpserver import Context  # type: ignore
        from mcp.server.subscriptions import InMemorySubscriptionBus  # type: ignore

        bus = InMemorySubscriptionBus()
        base = sdk_server("proxy", subscriptions=bus, log_level=options.get("log_level", "INFO"))
        server = base._lowlevel_server  # noqa: SLF001
        publisher = Context(subscriptions=bus)
    else:
        # The 1.x SDK reads transport settings at construction, including DNS rebinding protection.
        from inspect import signature

        settings = _supported(sdk.FastMCP, options)
        if "settings" in signature(sdk.FastMCP).parameters:  # Older releases take **settings.
            from mcp.server.fastmcp.server import Settings

            settings.update({k: v for k, v in options.items() if v is not None and k in Settings.model_fields})
        base = sdk.FastMCP("proxy", **settings)
        server = base._mcp_server  # noqa: SLF001

    def update(app):
        # Keep the managers' indexes (including encoded URIs) together with the registrations.
        base._tool_manager, base._resource_manager, base._prompt_manager = app._tool_manager, app._resource_manager, app._prompt_manager  # noqa: SLF001

    return base, update, _notifier(server, publisher)


def _load_module(name: str):
    from reactivity.hmr.core import _loader

    if name in sys.modules:
        return sys.modules[name]
    is_file = Path(name).is_file()
    spec = ModuleSpec(name, _loader, origin=name) if is_file else find_spec(name)
    if spec is None or spec.loader is not _loader or name in sys.modules:
        return import_module(name)

    # import_module would discard the reactive module (and our subscriptions) if the first load failed.
    sys.modules[name] = module = module_from_spec(spec)
    parent, _, child = name.rpartition(".")
    if parent and not is_file:
        setattr(sys.modules[parent], child, module)
    return module


def mcp_server(target: str):
    return _serve(target, {})


@asynccontextmanager
async def _serve(target: str, options: dict) -> AsyncIterator[Any]:
    from asyncio import TaskGroup
    from traceback import print_exc

    from reactivity import derived
    from reactivity.hmr.core import HMR_CONTEXT, AsyncReloader
    from reactivity.hmr.hooks import call_post_reload_hooks, call_pre_reload_hooks

    name, attr = target.rsplit(":", 1)

    def load():
        try:
            return getattr(module, attr)
        except Exception as error:
            # A failed import can abort before the attribute read. Subscribe to it for the next save.
            with suppress(Exception):
                getattr(module, attr)
            return error

    async def announce():
        try:
            await notify()
        except Exception:
            print_exc()

    def refresh():
        app = current()
        if isinstance(app, Exception):
            raise app
        update(app)
        # The 1.x SDK caches tool schemas until the next tools/list, even for a proxy.
        getattr(getattr(base, "_mcp_server", None), "_tool_cache", {}).clear()
        tasks.create_task(announce())

    async with AsyncExitStack() as stack:
        reloader = AsyncReloader(".")
        stack.callback(sys.meta_path.remove, sys.meta_path[0])  # AsyncReloader installs a finder but doesn't remove it.
        reloader.error_filter.exclude_filenames.add(__file__)

        call_pre_reload_hooks()
        module = _load_module(name)
        current = stack.enter_context(derived(load, context=HMR_CONTEXT))
        base, update, notify = _backend(current(), options)
        tasks = await stack.enter_async_context(TaskGroup())
        reload_app = stack.enter_context(HMR_CONTEXT.effect(refresh, call_immediately=False))
        with reloader.error_filter:
            reload_app()
        call_post_reload_hooks()

        tasks.create_task(reloader.start_watching())
        stack.callback(reloader.stop_watching)
        yield base


def _supported(fn, options):
    from inspect import signature

    params = signature(fn).parameters
    return {k: v for k, v in options.items() if v is not None and k in params}


async def run_with_hmr(target: str, log_level: str | None = None, transport: Literal["stdio", "http", "sse", "streamable-http"] = "stdio", **kwargs):
    if log_level:
        kwargs["log_level"] = log_level
    if transport == "stdio":
        kwargs["show_banner"] = False
    elif path := kwargs.get("path"):
        kwargs["sse_path" if transport == "sse" else "streamable_http_path"] = path

    async with _serve(target, kwargs) as mcp:
        if hasattr(mcp, "run_async"):
            # FastMCP forwards kwargs to the transport. Older releases take fewer options.
            runner = mcp.run_stdio_async if transport == "stdio" else mcp.run_http_async
            return await mcp.run_async(transport, **_supported(runner, kwargs))

        if log_level:
            from logging import getLogger

            getLogger().setLevel(log_level)  # the target may already have called basicConfig
        if transport == "stdio":
            return await mcp.run_stdio_async()
        runner = mcp.run_sse_async if transport == "sse" else mcp.run_streamable_http_async
        return await runner(**_supported(runner, kwargs))


def cli(argv: list[str] = sys.argv[1:]):
    from argparse import SUPPRESS, ArgumentParser

    parser = ArgumentParser("mcp-hmr", description="Hot Reloading for MCP Servers • Automatically reload on code changes")
    if sys.version_info >= (3, 14):
        parser.suggest_on_error = True
    parser.add_argument("target", help="The import path of the server instance. Supports module:attr and path:attr")
    parser.add_argument("-t", "--transport", choices=["stdio", "http", "sse", "streamable-http"], default="stdio", help="Transport protocol to use (default: stdio)")
    parser.add_argument("-l", "--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"], type=str.upper, default=None)
    parser.add_argument("--host", default="localhost", help="Host to bind to for http/sse transports (default: localhost)")
    parser.add_argument("--port", type=int, default=None, help="Port to bind to for http/sse transports (default: 8000)")
    parser.add_argument("--path", default=None, help="Route path for the server (default: /mcp for http, /sse for sse)")
    parser.add_argument("--stateless", action="store_true", help="Shortcut for `stateless_http=True` and `json_response=True`")
    parser.add_argument("--no-cors", action="store_true", help="Disable permissive CORS on the FastMCP HTTP runner")
    parser.add_argument("--version", action="version", version=f"mcp-hmr {__version__}", help=SUPPRESS)

    if not argv:
        parser.print_help()
        return

    args = parser.parse_args(argv)

    target: str = args.target

    if ":" not in target[1:-1]:
        parser.exit(1, f"The target argument must be in the format 'module:attr' (e.g. 'main:app') or 'path:attr' (e.g. './path/to/main.py:app'). Got: '{target}'")

    kwargs = args.__dict__

    if args.transport == "streamable-http":
        args.transport = "http"

    if kwargs.pop("stateless"):
        if args.transport != "http":
            parser.exit(1, "--stateless can only be used with the http transport.")
        args.json_response = True
        args.stateless_http = True

    if kwargs.pop("no_cors"):
        if args.transport != "http":
            parser.exit(1, "--no-cors can only be used with the http transport.")
    elif args.transport == "http" and find_spec("fastmcp") is not None:
        from starlette.middleware import Middleware, cors

        args.middleware = [Middleware(cors.CORSMiddleware, allow_origins="*", allow_methods="*", allow_headers="*", expose_headers="*")]

    if args.transport != "stdio":
        args.uvicorn_config = {"timeout_graceful_shutdown": 1e-100}  # align with upstream behavior but prevent error messages when no clients are connected

    from asyncio import run

    if (cwd := str(Path.cwd())) not in sys.path:
        sys.path.append(cwd)

    module = target.rsplit(":", 1)[0]
    if (file := Path(module)).is_file():
        sys.path.insert(0, str(file.parent))

    try:
        run(run_with_hmr(**kwargs))
    except ModuleNotFoundError as e:
        # Importing a dotted target also runs its parents. Surface their missing dependencies verbatim.
        if e.name is None or (module != e.name and not module.startswith(f"{e.name}.")):
            raise
        parser.exit(1, f"The target '{module}' not found. Please provide a valid module name or a file path.")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
