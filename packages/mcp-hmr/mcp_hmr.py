import sys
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


def proxy_backend():
    """For mcp 1.x, where nothing can swap a live server's contents: front the target with a FastMCP proxy."""

    from contextlib import contextmanager, suppress
    from inspect import signature

    from fastmcp import Client, FastMCP

    try:  # fastmcp 3 moved the proxy module and split `create_proxy` out of `FastMCP.as_proxy`
        from fastmcp.server import create_proxy  # type: ignore
        from fastmcp.server.providers.proxy import ProxyClient  # type: ignore

        fastmcp3 = True
    except ImportError:
        from fastmcp.server.proxy import ProxyClient

        fastmcp3 = False

    # fastmcp 3 dropped this kwarg together with the metadata it used to suppress
    no_meta: dict[str, Any] = {} if fastmcp3 else {"include_fastmcp_meta": False}

    # Handing `create_proxy` the target itself rather than a `ProxyClient` is what makes fastmcp 4 mirror the
    # front connection's protocol era onto the backend per request. Wrapping it first pins the backend to the
    # client's own era instead: `ProxyClient` defaults to `"legacy"`, which refuses every modern-envelope call,
    # and pinning `"auto"` fixes the calls but drops the back-channel a legacy front needs for sampling and
    # elicitation. Only fastmcp 4 negotiates eras at all; before it, `ProxyClient` is what forwards those.
    era_negotiated = "mode" in signature(Client.__init__).parameters

    def backend(app):
        return app if era_negotiated else ProxyClient(app)

    base_app = FastMCP(name="proxy", **no_meta)

    notify = _fastmcp_notifier(base_app)

    if fastmcp3:  # fastmcp 3 replaced `_mounted_servers` (and the per-manager copies older 2.x kept) with a single `providers` list

        @contextmanager
        def mount(app):
            base_app.mount(create_proxy(backend(app)))  # type: ignore
            provider = base_app.providers[-1]  # type: ignore
            try:
                yield
            finally:  # unmount
                base_app.providers.remove(provider)  # type: ignore

    else:

        @contextmanager
        def mount(app):
            base_app.mount(proxy := FastMCP.as_proxy(backend(app)), as_proxy=False)
            try:
                yield
            finally:  # unmount
                for mounted_server in list(base_app._mounted_servers):  # noqa: SLF001
                    if mounted_server.server is proxy:
                        base_app._mounted_servers.remove(mounted_server)  # noqa: SLF001
                        # for older FastMCP versions
                        with suppress(AttributeError):
                            base_app._tool_manager._mounted_servers.remove(mounted_server)  # type: ignore  # noqa: SLF001
                            base_app._resource_manager._mounted_servers.remove(mounted_server)  # type: ignore  # noqa: SLF001
                            base_app._prompt_manager._mounted_servers.remove(mounted_server)  # type: ignore  # noqa: SLF001
                        break

    return base_app, mount, notify


def _sdk_backend():
    from contextlib import contextmanager

    from mcp import server as sdk

    publisher = None
    base: Any
    if hasattr(sdk, "MCPServer"):
        from mcp.server.mcpserver import Context  # type: ignore
        from mcp.server.subscriptions import InMemorySubscriptionBus  # type: ignore

        bus = InMemorySubscriptionBus()
        base = sdk.MCPServer("proxy", subscriptions=bus)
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

    @contextmanager
    def mount(app):
        # Keep the managers' indexes (including encoded URIs) together with the registrations.
        base._tool_manager, base._resource_manager, base._prompt_manager = app._tool_manager, app._resource_manager, app._prompt_manager  # noqa: SLF001
        getattr(server, "_tool_cache", {}).clear()
        yield

    return base, mount, _notifier(server, publisher)


def pick_backend(app):
    from mcp import server as sdk

    if isinstance(app, getattr(sdk, "MCPServer", ())) or find_spec("fastmcp") is None:
        return _sdk_backend()
    return proxy_backend()


def mcp_server(target: str):
    module, attr = target.rsplit(":", 1)

    from asyncio import Event, Lock, TaskGroup
    from contextlib import asynccontextmanager
    from traceback import print_exc

    from reactivity import async_effect, derived
    from reactivity.hmr.core import HMR_CONTEXT, AsyncReloader, _loader
    from reactivity.hmr.hooks import call_post_reload_hooks, call_pre_reload_hooks

    base_app: Any = ...  # base_app / mount / notify are picked from the target itself on first load
    mount: Any = ...
    notify: Any = ...

    lock = Lock()

    async def notify_quietly():
        try:  # a notification is best-effort: failing to tell clients about a reload must not take the server down with it
            await notify()
        except Exception:
            print_exc()

    async def using(app, stop_event: Event, finish_event: Event):
        async with lock:
            try:
                with mount(app):
                    tg.create_task(notify_quietly())
                    await stop_event.wait()
            except Exception:  # an unmountable target (a wrong `attr`, or a backend the blind first-load pick got wrong) must not take the connection down with it
                print_exc()
            finally:
                finish_event.set()

    if Path(module).is_file():  # module:attr

        def load_app():
            if (mod := sys.modules.get(module)) is None:  # keyed by path, not a fixed name: two `mcp_server` contexts in one process must not share a module
                sys.modules[module] = mod = module_from_spec(ModuleSpec(module, _loader, origin=module))
            return getattr(mod, attr)

    else:  # path:attr

        def load_app():
            if (mod := sys.modules.get(module)) is None:
                spec = find_spec(module)
                if spec.loader is not _loader:  # type: ignore  # installed or outside the watched roots: not reloadable anyway, and `module_from_spec` alone would never execute it
                    return getattr(import_module(module), attr)
                # not `import_module`: a module whose body raises is purged from `sys.modules`, and the replacement built on retry would carry none of our subscriptions
                sys.modules[module] = mod = module_from_spec(spec)  # type: ignore
            return getattr(mod, attr)

    @derived(context=HMR_CONTEXT)
    def get_app():
        try:
            return load_app()
        except Exception:
            pass  # a failing load aborts before the attribute itself is ever read, so we'd only be subscribed to the load — retry now that it has settled, to also subscribe to the attribute a fixed module will define
        try:
            return load_app()
        except Exception as e:
            return e  # a broken load must still yield a *value*: a derived that never held one stays "unset", and its first success would notify nobody

    stop_event: Event | None = None
    finish_event: Event = ...  # type: ignore
    tg: TaskGroup = ...  # type: ignore

    @async_effect(context=HMR_CONTEXT, call_immediately=False)
    async def main():
        nonlocal stop_event, finish_event, base_app, mount, notify

        if stop_event is not None:
            stop_event.set()
            await finish_event.wait()

        app = get_app()
        if base_app is ...:  # a failed first load still needs a server to hand to the transport, so the client can connect and pick up the fix
            base_app, mount, notify = pick_backend(app)
        if isinstance(app, Exception):
            raise app

        tg.create_task(using(app, stop_event := Event(), finish_event := Event()))

    class Reloader(AsyncReloader):
        def __init__(self):
            super().__init__(".")  # this inserts a `ReactiveModuleFinder` at the front of `sys.meta_path`, and 0.7.6.3 offers no way to take it back out
            self.finder = sys.meta_path[0]
            self.error_filter.exclude_filenames.add(__file__)

        async def __aenter__(self):
            call_pre_reload_hooks()
            try:
                with self.error_filter:  # a broken module is reported and then waited on, exactly like every later reload
                    await main()
            finally:
                call_post_reload_hooks()
                tg.create_task(self.start_watching())

        async def __aexit__(self, *_):
            self.stop_watching()
            main.dispose()
            if self.finder in sys.meta_path:  # else every `mcp_server()` in a process leaves one behind
                sys.meta_path.remove(self.finder)
            if stop_event:
                stop_event.set()

    @asynccontextmanager
    async def _():
        nonlocal tg
        async with TaskGroup() as tg, Reloader():
            if base_app is ...:  # `pick_backend` raised, and the error filter reported it — there is no server to serve, and no edit that would make one
                raise SystemExit(1)
            yield base_app

    return _()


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

    if (file := Path(module_or_path := target[: target.rindex(":")])).is_file():
        sys.path.insert(0, str(file.parent))
    else:
        if "." in module_or_path:  # find_spec may cause implicit imports of parent packages
            from reactivity.hmr.core import patch_meta_path

            patch_meta_path()

        try:
            found = find_spec(module_or_path) is not None
        except ModuleNotFoundError as e:  # a dotted name raises instead of returning `None` when a parent is missing — but importing it also runs the parents, so only the target's own absence belongs here
            if e.name is None or (module_or_path != e.name and not module_or_path.startswith(f"{e.name}.")):  # `zqx_app.main` missing `zqx` is a missing dependency, not a missing target
                raise
            found = False

        if not found:
            parser.exit(1, f"The target '{module_or_path}' not found. Please provide a valid module name or a file path.")

    try:  # noqa: SIM105
        run(run_with_hmr(**kwargs))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
