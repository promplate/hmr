import sys
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from importlib import import_module
from importlib.machinery import ModuleSpec
from importlib.util import find_spec, module_from_spec
from pathlib import Path
from typing import Any
from weakref import WeakSet

__version__ = "0.0.4"

__all__ = "mcp_server", "run_with_hmr"


def _notifier(server, publisher=None):
    """Track handshake clients on this server only. Newer clients opt in with subscriptions/listen."""
    from asyncio import gather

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


def _sdk_backend():
    from mcp import server as sdk

    publisher = None
    base: Any
    if sdk_server := getattr(sdk, "MCPServer", None):
        from mcp.server.mcpserver import Context  # type: ignore
        from mcp.server.subscriptions import InMemorySubscriptionBus  # type: ignore

        bus = InMemorySubscriptionBus()
        base = sdk_server("proxy", subscriptions=bus)
        server = base._lowlevel_server  # noqa: SLF001
        publisher = Context(subscriptions=bus)
    else:
        base = sdk.FastMCP("proxy")
        server = base._mcp_server  # noqa: SLF001

    # Handshake clients only refresh their lists if we advertise the capability.
    initialize = server.create_initialization_options

    def advertise(notification_options=None, *args, **kwargs):  # noqa: ARG001
        return initialize(sdk.NotificationOptions(tools_changed=True, resources_changed=True, prompts_changed=True), *args, **kwargs)

    server.create_initialization_options = advertise

    def update(app):
        # Keep the managers' indexes (including encoded URIs) together with the registrations.
        base._tool_manager, base._resource_manager, base._prompt_manager = app._tool_manager, app._resource_manager, app._prompt_manager  # noqa: SLF001

    return base, update, _notifier(server, publisher)


def _backend(app):
    from mcp import server as sdk

    if isinstance(app, getattr(sdk, "MCPServer", ())) or find_spec("fastmcp") is None:
        return _sdk_backend()
    return _proxy_backend()


def _load_module(name: str):
    from reactivity.hmr.core import _loader

    if name in sys.modules:
        return sys.modules[name]
    spec = ModuleSpec(name, _loader, origin=name) if Path(name).is_file() else find_spec(name)
    if spec is None or spec.loader is not _loader:
        return import_module(name)

    # import_module would discard the reactive module (and our subscriptions) if the first load failed.
    sys.modules[name] = module = module_from_spec(spec)
    return module


@asynccontextmanager
async def mcp_server(target: str):
    from asyncio import TaskGroup
    from traceback import print_exc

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
        current = stack.enter_context(HMR_CONTEXT.derived(load))
        base, update, notify = _backend(current())
        tasks = await stack.enter_async_context(TaskGroup())
        reload_app = stack.enter_context(HMR_CONTEXT.effect(refresh, call_immediately=False))
        with reloader.error_filter:
            reload_app()
        call_post_reload_hooks()

        tasks.create_task(reloader.start_watching())
        stack.callback(reloader.stop_watching)
        yield base


def _supported(runner, kwargs: dict):
    """Runner signatures drift across SDK versions (`log_level` only reached `run_stdio_async` in fastmcp 2.13, and `MCPServer`'s runners take a far narrower set).

    Filtering by signature also drops the `None` defaults argparse supplies, so the runner's own defaults win.
    """
    from inspect import Parameter, signature

    kwargs = {k: v for k, v in kwargs.items() if v is not None}
    params = signature(runner).parameters
    if any(p.kind is Parameter.VAR_KEYWORD for p in params.values()):  # `run_async` forwards the rest to the transport, so filtering would silently drop them
        return kwargs
    return {k: v for k, v in kwargs.items() if k in params}


def _sdk_kwargs(runner, kwargs: dict, path_key: str):
    """The SDK's own runners name the route path per transport, and take no middleware."""
    if path := kwargs.get("path"):
        kwargs = kwargs | {path_key: path}
    if kwargs.get("middleware"):
        print("mcp-hmr: CORS is unavailable without fastmcp — the SDK's own runners take no middleware", file=sys.stderr)
    return _supported(runner, kwargs)


def _apply_settings(mcp, kwargs: dict):
    """mcp 1.x's own `FastMCP` takes no runner kwargs at all — host, port and route path come from `settings`."""
    host = kwargs.get("host")
    if host is not None and host not in ("127.0.0.1", "localhost", "::1"):
        # 1.x auto-enables DNS-rebinding protection when *constructed* on a loopback host, and we build the
        # outer server long before `--host` reaches here — so the allowlist would reject the very address the
        # socket now binds. Serving a non-loopback host is an explicit request; honor it rather than 421.
        mcp.settings.transport_security = None
    if log_level := kwargs.get("log_level"):
        from logging import getLogger

        getLogger().setLevel(log_level)  # 1.x configures logging while *constructing* the server, and its `basicConfig` is a no-op by the time `--log-level` reaches us

    settings = {key: kwargs.get(key) for key in ("host", "port", "log_level", "json_response", "stateless_http")}
    if path := kwargs.get("path"):
        settings |= {"streamable_http_path": path, "sse_path": path}
    for key, value in settings.items():
        if value is not None:
            setattr(mcp.settings, key, value)


async def run_with_hmr(target: str, log_level: str | None = None, transport="stdio", **kwargs):
    async with mcp_server(target) as mcp:
        if not hasattr(mcp, "run_async"):  # one of the SDK's own servers — its runners take no `log_level`, and mcp 1.x's take nothing at all
            kwargs |= {"log_level": log_level}
            if hasattr(mcp, "_mcp_server"):  # mcp 1.x's `FastMCP` reads host, port and paths off `settings` instead of from its runners — `MCPServer` names its inner server `_lowlevel_server`
                _apply_settings(mcp, kwargs)
            match transport:
                case "stdio":
                    return await mcp.run_stdio_async(**_sdk_kwargs(mcp.run_stdio_async, kwargs, ""))
                case "sse":
                    return await mcp.run_sse_async(**_sdk_kwargs(mcp.run_sse_async, kwargs, "sse_path"))
                case _:
                    return await mcp.run_streamable_http_async(**_sdk_kwargs(mcp.run_streamable_http_async, kwargs, "streamable_http_path"))
        kwargs |= {"log_level": log_level}
        match transport:
            case "stdio":
                await mcp.run_stdio_async(**_supported(mcp.run_stdio_async, kwargs | {"show_banner": False}))
            case "http" | "streamable-http":
                await mcp.run_http_async(**_supported(mcp.run_http_async, kwargs))
            case "sse":
                # for older FastMCP versions
                if hasattr(mcp, "run_sse_async"):
                    await mcp.run_sse_async(**_supported(mcp.run_sse_async, kwargs))
                else:
                    await mcp.run_http_async(transport="sse", **_supported(mcp.run_http_async, kwargs))
            case _:
                await mcp.run_async(transport, **_supported(mcp.run_async, kwargs))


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
