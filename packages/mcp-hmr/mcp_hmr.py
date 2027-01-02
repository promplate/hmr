import sys
from asyncio import TaskGroup, gather
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, nullcontext
from copy import copy
from importlib import import_module
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from importlib.util import LazyLoader, find_spec, module_from_spec
from inspect import currentframe, signature
from pathlib import Path
from threading import RLock, get_ident
from weakref import WeakKeyDictionary, WeakSet, ref

__version__ = "0.0.3.5"

__all__ = "mcp_server", "run_with_hmr"


def _notifier(app):
    from logging import getLogger

    from anyio import BrokenResourceError, ClosedResourceError

    server = app._mcp_server  # noqa: SLF001
    if not hasattr(app, "notify_tools_changed"):  # FastMCP < 4.2.5
        # Older stdio runners override FastMCP's defaults to advertise only tool changes.
        initialize = server.create_initialization_options

        def advertise(notification_options=None, *args, **kwargs):  # noqa: ARG001
            return initialize(None, *args, **kwargs)

        server.create_initialization_options = advertise

    connections = WeakSet()
    if hasattr(server, "add_notification_handler"):  # mcp 2.x
        from mcp.types import NotificationParams

        async def initialized(ctx, _params):
            # On mcp 2.x the session expires after each request, but the connection survives it.
            connections.add(ctx.session._connection)  # noqa: SLF001

        server.add_notification_handler("notifications/initialized", NotificationParams, initialized)
    else:
        from mcp.types import InitializedNotification

        handle = server._handle_message  # noqa: SLF001

        async def track(message, session, *args, **kwargs):
            result = await handle(message, session, *args, **kwargs)
            if isinstance(getattr(message, "root", None), InitializedNotification):
                connections.add(session)
            return result

        server._handle_message = track  # noqa: SLF001

    async def send(connection):
        for send_change in (connection.send_tool_list_changed, connection.send_resource_list_changed, connection.send_prompt_list_changed):
            try:
                await send_change()
            except (BrokenResourceError, ClosedResourceError):
                return
            except Exception:
                getLogger(__name__).exception("MCP notification failed in %s", send_change.__name__)

    async def notify():
        await gather(*(send(c) for c in connections))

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

        client: ProxyClient
        base = FastMCPProxy(name="proxy", client_factory=lambda: client.new(), include_fastmcp_meta=False)

        def update(app):
            nonlocal client
            client = ProxyClient(app)

    sdk = base._mcp_server  # noqa: SLF001
    if (cache := getattr(sdk, "_tool_cache", None)) is None:
        return base, update

    from mcp.types import ListToolsRequest

    generation = 0

    def replace(app):
        nonlocal generation
        update(app)
        generation += 1
        cache.clear()

    list_tools = sdk.request_handlers[ListToolsRequest]

    async def current_tools(request):
        # FastMCP 2.x can yield during context cleanup after middleware returns.
        # Check the generation after SDK 1.x writes the cache, before any caller can read it.
        while True:
            started = generation
            result = await list_tools(request)
            if started == generation:
                return result
            cache.clear()

    sdk.request_handlers[ListToolsRequest] = current_tools
    return base, replace


_targets: list["_Target"] = []
_imports: list[tuple[str, "_Target"]] = []
_finders = {}
_finder_lock = RLock()
_saved_imports = set()
_hosts = WeakKeyDictionary()
_retired = WeakSet()


def _computation(module):
    # ReactiveModule.load is exposed only to callers inside reactivity.hmr.
    return object.__getattribute__(module, "_ReactiveModule__load")


def _dispose(module):
    # hmr 0.7.0 leaves failed loads dirty. Reading traceback locals can run the import again.
    load = _computation(module)
    load.dirty = False
    load.dispose()


def _target(path, package):
    # Two packages can symlink the same file but resolve its relative imports differently.
    return next((t for t in _targets if t.path == path and t.spec.parent == package), None)


def _import_of(source):
    for _, entry in reversed(_imports):
        if entry.loader is not None and entry.source is source:
            return entry
    # A cached host import keeps the path it loaded even if its symlink has since changed.
    return next((entry for entry in _hosts if entry.source is source), None)


def _pause(entry):
    # Preserve the reactive graph without keeping the watcher subscribed between runs.
    load = _computation(entry.source)
    _hosts[entry] = load.dirty, tuple(load.dependencies)
    _dispose(entry.source)


def _scoped_filter(stack, factory, *args):
    from reactivity.hmr import fs

    # hmr >= 0.7.3 appends a filesystem filter that retains the finder.
    filters = getattr(fs, "_filters", [])
    count = len(filters)
    instance = factory(*args)
    if len(filters) == count + 1:
        added = filters[count]

        def remove():
            with _finder_lock:
                filters.remove(added)

        stack.callback(remove)
    return instance


def _watch_saved_imports(stack, root):
    from reactivity.hmr.core import ReactiveModuleFinder

    # Share the finder across nested imports on this thread without counting it as a server.
    key = get_ident(), root
    if key in _saved_imports:
        return

    class Finder(ReactiveModuleFinder):
        def find_spec(self, *args, **kwargs):
            spec = super().find_spec(*args, **kwargs)
            if spec and spec.origin:
                spec.loader = _Target(Path(spec.origin), spec, None, _record_host, root=root)
            return spec

    # A nested import can itself become a future target. Keep its cached module reactive.
    # Serialize installation with other changes to the filter list and sys.meta_path.
    with _finder_lock:
        finder = _scoped_filter(stack, Finder, (root,))
        sys.meta_path.insert(0, finder)
    _saved_imports.add(key)
    stack.callback(_saved_imports.remove, key)
    stack.callback(sys.meta_path.remove, finder)


def _resume_hosts():
    from reactivity.hmr.core import HMR_CONTEXT

    readers = {}
    dirty = set()
    for entry, paused in _hosts.items():
        host = entry.source
        # The two ends of a re-export can resume at different server startups.
        for dep in _computation(host).dependencies if paused is None else paused[1]:
            readers.setdefault(dep, []).append(entry)
        if paused is None or sys.modules.get(host.__name__) is not host:
            continue
        pending, dependencies = paused
        _hosts[entry] = None  # Only pause hosts that actually resumed.
        load = _computation(host)
        with HMR_CONTEXT.leaf.enter(load):
            for dep in dependencies:
                dep.track()
        # Re-import on demand if a module or one of its exported names was retired.
        if pending or not _retired.isdisjoint(dependencies) or any(type(v) is type(host) and v in _retired for v in vars(host).values()):
            dirty.add(load)
    # Follow re-exports through other cached host modules, regardless of import order.
    while dirty:
        load = dirty.pop()
        load.dirty = True
        for name in load.subscribers:
            for entry in readers.get(name, ()):
                if (paused := _hosts[entry]) is not None:
                    _hosts[entry] = True, paused[1]  # Keep the reload pending until the host restores it.
                elif not (reader := _computation(entry.source)).dirty:
                    dirty.add(reader)


def _retire(source):
    _retired.add(source)
    _retired.update(_computation(source).subscribers)


def _unload(name, entry):
    from types import ModuleType

    from reactivity.hmr.core import ReactiveModule

    source = entry.source
    if source is None:
        return
    # Failed imports and replacements can remove the original module before cleanup.
    if entry.loader is not None:
        if not entry.shared and sys.modules.get(name) is source:
            _pause(entry)
            return
        _retire(source)
        _dispose(source)
    if sys.modules.get(name) is source:
        del sys.modules[name]
    parent, _, child = name.rpartition(".")
    package = sys.modules.get(parent)
    # Bypass lazy package lookups, but still clear stale children on ModuleType subclasses.
    if not issubclass(type(package), ModuleType):
        return
    reactive = type(package) is ReactiveModule
    namespace = vars(package) if reactive else vars(ModuleType)["__dict__"].__get__(package)
    if namespace.get(child) is source:
        # A host can evict or replace a child without updating the parent package.
        if (replacement := sys.modules.get(name)) is not None:
            namespace[child] = replacement
            return
        del namespace[child]
        if reactive:
            # Clearing the signal through normal deletion can reimport a file during teardown.
            package._ReactiveModule__namespace_proxy._keys[child]._value = False  # type: ignore  # noqa: SLF001


def _clear_imports(imports):
    while imports:
        _unload(*imports.pop())


def _record_host(item):
    # A host can first read a lazy plugin after the original watcher has stopped.
    _, entry = item
    if entry.loader is not None and entry.cached is None:  # A server spec can become a lazy host import.
        entry.record = _record_host
    elif _finders:
        _imports.append(item)
    else:
        # A host can cache the module after exec_module returns.
        _pause(entry)


class _FileSpec(ModuleSpec):
    # The unique cache key is a path. Its dots don't denote a Python package.
    @property
    def parent(self):
        return ""


class _Target(Loader):
    # Only alias running targets. Ordinary imports can share a file but have different packages.
    users = 0
    cached: bool | None = None
    previous: dict | None = None

    def __init__(self, path, spec, source, record, active=None, root=None):
        self.active = active
        self.root = root
        self.path = path
        self.source = source
        self.record = record
        self.spec = spec
        self.loader = spec.loader if source is None else None
        self.aliases = WeakKeyDictionary()

    @property
    def shared(self):
        # A saved server spec can outlive the session that discovered it.
        return self.active is not None and self.active()

    def watch(self, module):
        from reactivity.hmr import fs
        from reactivity.hmr.core import HMR_CONTEXT, ReactiveModule

        load = _computation(module)
        recompute = load.recompute

        def read():
            if self.cached is None:
                # A plugin can run directly from a spec without ever entering sys.modules.
                self.cached = sys.modules.get(self.spec.name) is module
            # on_dispose looks up the executing module by path, even for lazy and shared files.
            path = module._ReactiveModule__file.resolve()  # noqa: SLF001
            if self.path != path and ReactiveModule.instances.get(self.path) is module:
                del ReactiveModule.instances[self.path]
            self.path = path
            ReactiveModule.instances[path] = module
            try:
                with ExitStack() as stack:
                    # A saved spec can first run after the host changes directories or starts watching another project.
                    if self.root is not None and self.root not in _finders.values():
                        _watch_saved_imports(stack, self.root)
                    recompute()
                    # The hmr 0.7.0 audit hook only checks the root computation stack.
                    if not hasattr(fs, "_filters") and HMR_CONTEXT.leaf is not HMR_CONTEXT:
                        dependencies = tuple(load.dependencies)
                        with HMR_CONTEXT.leaf.enter(load):
                            fs.track(path)
                            for dep in dependencies:
                                dep.track()
            except BaseException:
                if self.record is _record_host:  # Lazy loads can bypass exec_module.
                    _dispose(module)
                raise
            if self.record is not None:
                self.record((self.spec.name, self))
                self.record = None

        load.recompute = read

    def create_module(self, spec):
        locations = spec.submodule_search_locations
        # The target or the destination of a symlink can change after find_spec().
        assert spec.origin is not None
        self.path = Path(spec.origin).resolve()
        if alias := _target(self.path, spec.parent):
            if locations is not None and not locations:
                locations[:] = [str(Path(spec.origin).parent)]
            self.aliases[alias.source] = alias.spec
            self.record((spec.name, alias))
            return alias.source

        # HMR derives __path__ from the origin, which can be a symlinked __init__.py.
        package_dir = locations[0] if locations else None
        assert self.loader is not None
        # A saved spec can create multiple modules. Keep each import's path and subscriptions separate.
        entry = copy(self)
        entry.source = self.loader.create_module(spec)
        entry.watch(entry.source)
        if locations is not None and package_dir:
            entry.source.__path__[:] = locations[:] = [package_dir]
        # LazyLoader can load the reactive namespace without calling our exec_module.
        if isinstance(spec.loader, LazyLoader):
            entry.record = None
            self.record((spec.name, entry))
        return entry.source

    def exec_module(self, module):
        if (original := self.aliases.pop(module, None)) is not None:
            module.__spec__ = original  # importlib temporarily assigned the alias spec.
            return

        assert self.loader is not None
        try:
            self.loader.exec_module(module)
        except BaseException:
            # A retry can replace this entry before the last server exits.
            _dispose(module)
            raise

    def pin(self, rollback=None):
        source, path = self.source, self.path
        if source is None or source.__file__ == str(path) or not _import_of(source):
            return

        def bind(file, spec):
            # on_dispose resolves __file__ from module globals.
            self.spec = spec
            object.__setattr__(source, "_ReactiveModule__file", file)
            object.__setattr__(source, "__file__", str(file))
            object.__setattr__(source, "__spec__", spec)
            vars(source).update(__file__=str(file), __spec__=spec)

        if rollback is not None:
            # Restore the pending read as well as the helper's original path on failed startup.
            original = source._ReactiveModule__file, self.spec  # noqa: SLF001

            @rollback.callback
            def restore():
                bind(*original)
                _computation(source).dirty = True

        # Pin this module without redirecting future loads from the host's saved spec.
        spec = copy(self.spec)
        spec.origin = str(path)
        bind(path, spec)

    def acquire(self):
        self.pin()
        self.users += 1

    def release(self):
        self.users -= 1
        if not self.users and not any(entry is self for _, entry in _imports):
            self.close()

    def close(self):
        _targets.remove(self)
        _retire(self.source)
        if self.previous is not None:
            _dispose(self.source)
            if sys.modules.get(key := str(self.path)) is self.source:
                del sys.modules[key]
                sys.modules.update(self.previous)


def _from_server():
    # Executor threads don't inherit request context, and unrelated FastMCP apps have their own.
    frame = currentframe()
    while frame:
        spec = frame.f_globals.get("__spec__")
        if isinstance(spec, _FileSpec) or (isinstance(spec, ModuleSpec) and isinstance(spec.loader, _Target) and spec.loader.shared):
            return True
        frame = frame.f_back
    return False


def _unwatch(finder):
    global _imports
    sys.meta_path.remove(finder)
    del _finders[finder]
    if not _finders:
        for target in tuple(_targets):
            target.close()
        for entry, paused in _hosts.items():
            if paused is None:
                _pause(entry)
        _clear_imports(_imports)
        _imports = []


def _load(module, rollback):
    from reactivity.hmr.core import ReactiveModule, _loader

    path = Path(module)
    source = None
    if not path.is_file():
        source = import_module(module)
        if not isinstance(source, ReactiveModule) or not source.__file__:
            return source, None
        path = cached.path if (cached := _import_of(source)) else Path(source.__file__).resolve()
    else:
        path = path.resolve()
    if entry := _target(path, source.__package__ if source else ""):
        return entry.source, entry

    # A running server may have imported this file before it became a target.
    if source is None and (live := ReactiveModule.instances.get(path)) and not live.__package__ and _import_of(live) and sys.modules.get(live.__name__) is live:
        source = live
    key = str(path)
    new = source is None
    if source is None:
        source = module_from_spec(_FileSpec(key, _loader, origin=key))
    _targets.append(entry := _Target(path, source.__spec__, source, None))
    # Roll back the target with its imports even if only the attribute lookup fails.
    rollback.callback(entry.close)
    if new:
        entry.previous = {key: sys.modules[key]} if key in sys.modules else {}
        sys.modules[key] = source
        entry.watch(source)
        _loader.exec_module(source)
    elif _computation(source).dirty and source.__file__ and Path(source.__file__).resolve() != path:
        # The first attribute lookup could otherwise reload a different file through a moved symlink.
        entry.pin(rollback)
    return entry.source, entry


@asynccontextmanager
async def mcp_server(target: str):
    from reactivity.hmr import fs
    from reactivity.hmr.core import HMR_CONTEXT, AsyncReloader
    from reactivity.hmr.hooks import call_post_reload_hooks, call_pre_reload_hooks

    module, attr = target.rsplit(":", 1)
    base_app, update = _proxy()
    notify = _notifier(base_app)

    errors = nullcontext()

    def refresh():
        with errors:
            update(getattr(source, attr))
            # Newer edits supersede all three notifications, even if a previous send is blocked.
            pending.close()
            pending.callback(tasks.create_task(notify()).cancel)

    class Reloader(AsyncReloader):
        def on_changes(self, files):
            # One file can feed multiple packages. The module index keeps only the last one.
            call_pre_reload_hooks()
            with self.error_filter:
                with HMR_CONTEXT.batch():
                    for path in files:
                        fs.notify(path)
                # A dependency used only inside tools has no active effect to pull its updates.
                # Several imports can share a path, and a host may have replaced one of them.
                for name, entry in tuple(_imports):
                    if not entry.shared or entry.path not in files or sys.modules.get(name, None if entry.cached else entry.source) is not entry.source:
                        continue
                    if (load := _computation(entry.source)).dependencies:
                        load()
            call_post_reload_hooks()

    async with AsyncExitStack() as stack:
        root = str(Path.cwd())
        with _finder_lock:
            reloader = _scoped_filter(stack, Reloader, ".")
            finder = sys.meta_path[0]  # AsyncReloader leaves its finder installed on exit.
        _finders[finder] = root
        stack.callback(_unwatch, finder)
        _resume_hosts()
        reloader.error_filter.exclude_filenames.add(__file__)

        # Reuse the target while letting Python bind the alias on its parent package.
        find = finder.find_spec
        imports = []
        owner = ref(finder)

        def resolve(fullname, path, target=None):
            spec = find(fullname, path, target)
            if spec and spec.origin:
                file = Path(spec.origin)
                if fullname == module:
                    if spec.submodule_search_locations is not None:
                        spec.submodule_search_locations[:] = [str(file.parent.resolve())]
                    spec.origin = str(file.resolve())
                shared = imports is not _imports or _from_server()

                def active():
                    return owner() in _finders or imports is _imports

                def record(item):
                    if active():
                        imports.append(item)
                    else:
                        _record_host(item)

                spec.loader = _Target(file, spec, None, record if shared else _record_host, active if shared else None, root)
            return spec

        finder.find_spec = resolve
        with ExitStack() as rollback:
            rollback.callback(_clear_imports, imports)
            call_pre_reload_hooks()
            try:
                source, entry = _load(module, rollback)
                tasks = await stack.enter_async_context(TaskGroup())
                pending = stack.enter_context(ExitStack())
                reload_app = stack.enter_context(HMR_CONTEXT.effect(refresh, call_immediately=False))
                # Before hmr 0.7.4, effects run outside the reloader's error filter.
                reload_app()
                errors = reloader.error_filter
            finally:
                call_post_reload_hooks()
            if entry:
                entry.acquire()
                stack.callback(entry.release)
            # Cached imports bypass the finder, so all active servers share the same lifetime.
            _imports.extend(imports)
            imports = _imports
            rollback.pop_all()

        tasks.create_task(reloader.start_watching())
        stack.callback(reloader.stop_watching)
        yield base_app


async def run_with_hmr(target: str, log_level: str | None = None, transport="stdio", **kwargs):
    async with mcp_server(target) as mcp:
        match transport:
            case "stdio":
                if "log_level" in signature(mcp.run_stdio_async).parameters:
                    await mcp.run_stdio_async(show_banner=False, log_level=log_level)
                else:  # Early FastMCP 2.12 releases lack the log_level option.
                    from logging import getLogger

                    with ExitStack() as stack:
                        if log_level:
                            logger = getLogger("FastMCP")
                            stack.callback(logger.setLevel, logger.level)
                            logger.setLevel(log_level.upper())
                        await mcp.run_stdio_async(show_banner=False)
            case "http" | "streamable-http":
                # FastMCP 2.12 reads json_response from the server settings.
                if "json_response" not in signature(mcp.run_http_async).parameters and (json_response := kwargs.pop("json_response", None)) is not None:
                    mcp.settings.json_response = json_response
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
