import sys
from collections.abc import Callable
from math import ceil
from pathlib import Path
from time import time
from typing import TYPE_CHECKING, Annotated, override

from typer import Argument, BadParameter, Option, Typer, secho

app = Typer(help="Hot Module Replacement for Uvicorn", add_completion=False, pretty_exceptions_enable=False, rich_markup_mode="markdown")


@app.command(no_args_is_help=True)
def main(
    slug: Annotated[str, Argument()] = "main:app",
    reload_include: list[str] = [str(Path.cwd())],  # noqa: B006, B008
    reload_exclude: list[str] = [".venv"],  # noqa: B006
    host: str = "localhost",
    port: int = 8000,
    env_file: Path | None = None,
    log_level: str | None = "info",
    refresh: Annotated[bool, Option("--refresh", help="Enable automatic browser page refreshing with `fastapi-reloader` (requires installation)")] = False,  # noqa: FBT002
    clear: Annotated[bool, Option("--clear", help="Clear the terminal before restarting the server")] = False,  # noqa: FBT002
    reload: Annotated[bool, Option("--reload", hidden=True)] = False,  # noqa: FBT002
    *,
    generations: Annotated[bool, Option("--generations", help="Experimental: swap ASGI applications and drain old connections without restarting Uvicorn")] = False,
    lifespan_overlap: Annotated[bool, Option("--lifespan-overlap/--no-lifespan-overlap", help="With --generations, allow candidate startup before the previous generation finishes cleanup")] = True,
    lifespan_shared: Annotated[str | None, Option(help="ASGI lifespan callable (module:attr) started once with --generations")] = None,
    startup_timeout: Annotated[float, Option(min=0.001, help="Generation lifespan startup timeout in seconds")] = 30,
    shutdown_timeout: Annotated[float, Option(min=0.001, help="Generation lifespan cleanup timeout in seconds")] = 30,
    drain_timeout: Annotated[float, Option(min=0, help="Seconds to drain a retired generation before closing its connections")] = 30,
):
    if not lifespan_overlap and not generations:
        raise BadParameter("--no-lifespan-overlap requires --generations")
    shared_module, _, shared_attr = (lifespan_shared or "").rpartition(":")
    if lifespan_shared is not None and (not generations or not shared_module or not shared_attr or ":" in shared_module):
        raise BadParameter("--lifespan-shared requires --generations and a module:attr callable")
    if reload:
        secho("\nWarning: The `--reload` flag is deprecated in favor of `--refresh` to avoid ambiguity.\n", fg="yellow")
        refresh = reload  # For backward compatibility, map reload to refresh
    if ":" not in slug:
        secho("Invalid slug: ", fg="red", nl=False)
        secho(slug, fg="yellow")
        exit(1)
    module, attr = slug.split(":")

    fragment = module.replace(".", "/")

    for path in ("", *sys.path):
        if (file := Path(path, f"{fragment}.py")).is_file():
            break
        if (file := Path(path, fragment, "__init__.py")).is_file():
            break
    else:
        secho("Module", fg="red", nl=False)
        secho(f" {module} ", fg="yellow", nl=False)
        secho("not found.", fg="red")
        exit(1)

    file = file.resolve()

    if module in sys.modules:
        return secho(
            f"It seems you've already imported `{module}` as a normal module. You should call `reactivity.hmr.core.patch_meta_path()` before it.",
            fg="red",
        )

    from asyncio import FIRST_COMPLETED, CancelledError, Event, Future, ensure_future, run, sleep, timeout, wait
    from contextlib import suppress
    from functools import cache, wraps
    from importlib import import_module
    from logging import getLogger
    from signal import SIGINT

    from reactivity import state
    from reactivity.hmr.core import HMR_CONTEXT, AsyncReloader, ReactiveModule, is_relative_to_any
    from reactivity.hmr.fs import fs_signals
    from reactivity.hmr.hooks import call_post_reload_hooks, call_pre_reload_hooks
    from reactivity.hmr.utils import on_dispose

    cwd = str(Path.cwd())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)

    def shutting_down():
        # The flag can change inside a synchronous signal handler, which cannot
        # schedule an async reload. Do not subscribe the reload computation.
        with HMR_CONTEXT.leaf.untrack():
            return server is not None and server.should_exit

    class Reloader(AsyncReloader):
        def __init__(self):
            super().__init__(str(file), [str(file), *reload_include], reload_exclude)
            self._ignored_paths = [Path(p).resolve() for p in self.excludes]
            self.error_filter.exclude_filenames.add(__file__)  # exclude error stacks within this file
            self.ready = Event()
            self._run = HMR_CONTEXT.async_derived(self.__run)

        async def __run(self):
            nonlocal need_restart
            if generations and shutting_down():
                return self.app
            if server and not generations:
                logger.warning("Application '%s' has changed. Restarting server...", slug)
                self.ready.clear()
                await main_loop_started.wait()
                need_restart = True
                server.should_exit = True
                await finish.wait()
            swapping = generations and server is not None
            if swapping:
                # Buffer filesystem changes until candidate startup finishes.
                main_loop_started.clear()
            try:
                candidate = getattr(import_module(module), attr)
                if refresh and generations:
                    candidate = _refresh_target(candidate)
                elif refresh:
                    # Restart mode can serve the imported app when browser refresh is unavailable.
                    self.app = candidate
                    candidate = _try_patch(candidate)
                if swapping:
                    assert wrapper is not None
                    logger.warning("Application '%s' has changed. Starting a new generation...", slug)
                    await wrapper.reload(candidate)
                    if refresh:
                        _try_refresh()
                self.app = candidate
                watched_paths = [Path(p).resolve() for p in self.includes]  # noqa: ASYNC240
                if all(is_relative_to_any(path, self._ignored_paths) or not is_relative_to_any(path, watched_paths) for path in ReactiveModule.instances):
                    logger.error("No files to watch for changes. The server will never reload.")
            except CancelledError:
                raise
            except BaseException:
                if not hasattr(self, "app"):
                    raise
                with self.error_filter:
                    raise
            finally:
                if swapping and server is not None and not shutting_down():
                    main_loop_started.set()
            return self.app

        async def run(self):
            while True:
                await self._run()
                if not self._run.dirty:  # in case user code changed during reload
                    break
            self.ready.set()

        async def __aenter__(self):
            from watchfiles import DefaultFilter, awatch

            watch_filter = DefaultFilter()
            priming = True

            # Prime the watcher before importing user code. Scheduling a task alone
            # does not guarantee that the native watcher is already listening.
            # Even a batch of ignored changes confirms that the watcher is ready.
            self.__watcher = awatch(
                self.entry,
                *self.includes,
                watch_filter=lambda change, path: priming or watch_filter(change, path),
                stop_event=self._stop_event,
                yield_on_timeout=True,
                rust_timeout=100,
            )
            self.__run_effect = HMR_CONTEXT.async_effect(self.run, call_immediately=False)
            try:
                self.__initial_events = {event for event in await anext(self.__watcher) if watch_filter(*event)}
                priming = False
                call_pre_reload_hooks()
                await self.__run_effect()
                call_post_reload_hooks()
                self.__reloader_task = ensure_future(self.start_watching())
            except BaseException:
                try:
                    await self.__watcher.aclose()
                finally:
                    self.__run_effect.dispose()
                raise
            return self

        async def __aexit__(self, *_):
            self.stop_watching()
            self.__reloader_task.cancel()
            try:
                with suppress(CancelledError):
                    await self.__reloader_task
            finally:
                self.__run_effect.dispose()
                await self.__watcher.aclose()

        async def start_watching(self):
            # Capture startup changes, but do not invalidate live modules until
            # lifespan startup completes. Cancellation also handles failed startup,
            # where main_loop_started will never be set.
            await main_loop_started.wait()
            self.on_events(self.__initial_events)
            async for events in self.__watcher:
                if events:
                    await main_loop_started.wait()
                    self.on_events(events)

        @override
        def on_changes(self, files: set[Path]):
            if generations and shutting_down():
                return
            files = {path for path in files if not is_relative_to_any(path, self._ignored_paths)}
            if files.intersection(ReactiveModule.instances) or files.intersection(path for path, s in fs_signals.items() if s.subscribers):
                if clear:
                    print("\033c", end="", flush=True)
                logger.warning("Watchfiles detected changes in %s. Reloading...", ", ".join(map(_display_path, files)))
                return super().on_changes(files)

    main_loop_started = Event()

    def until(func: Callable[[], bool]):
        future = Future()
        future.add_done_callback(lambda _: check.dispose())

        @HMR_CONTEXT.effect
        def check():
            if func():
                future.set_result(None)

        return future

    @cache
    def lazy_import_from_uvicorn():
        from uvicorn import Config, Server

        class _Server(Server):
            should_exit = state(False, context=HMR_CONTEXT)  # noqa: FBT003
            _hmr_shutdown_started = False

            async def _serve(self, sockets=None):
                # Uvicorn can replay SIGTERM as soon as this method returns.
                try:
                    await super()._serve(sockets)
                finally:
                    await self.finish_early_shutdown(sockets)

            async def finish_early_shutdown(self, sockets=None):
                if wrapper is None or self.force_exit:
                    return
                if not self.started:
                    # The outer finally observes cleanup errors after Uvicorn replays its signals.
                    with suppress(Exception):
                        await wrapper.shutdown()
                elif not self._hmr_shutdown_started:
                    await self.shutdown(sockets)

            def handle_exit(self, sig, frame):
                if self.force_exit and sig == SIGINT:
                    raise KeyboardInterrupt  # allow immediate shutdown on third interrupt
                if self.started and wrapper is not None:
                    wrapper.stop_accepting()
                return super().handle_exit(sig, frame)

            async def main_loop(self):
                main_loop_started.set()
                if await self.on_tick(0):
                    return

                async def ticking():
                    counter = 10
                    while not self.should_exit:
                        await sleep(1 - time() % 1)
                        self.should_exit |= await self.on_tick(counter)
                        counter += 10

                await wait((until(lambda: self.should_exit), ensure_future(ticking())), return_when=FIRST_COMPLETED)

            async def shutdown(self, sockets=None):
                if generations:
                    main_loop_started.clear()
                    assert wrapper is not None
                    wrapper.stop_accepting()
                if refresh:
                    _try_refresh()
                self._hmr_shutdown_started = True
                return await super().shutdown(sockets)

            async def _wait_tasks_to_complete(self):
                if refresh:
                    _try_refresh()
                if not generations:
                    await super()._wait_tasks_to_complete()
                    return
                try:
                    async with timeout(ceil(drain_timeout)):
                        await super()._wait_tasks_to_complete()
                except TimeoutError:
                    logger.error("Cancel %s running task(s), timeout graceful shutdown exceeded", len(self.server_state.tasks))
                    for task in tuple(self.server_state.tasks):
                        task.cancel(msg="Task cancelled, timeout graceful shutdown exceeded")
                    await super()._wait_tasks_to_complete()

        return _Server, Config

    __load = ReactiveModule.__load if TYPE_CHECKING else ReactiveModule._ReactiveModule__load  # noqa: SLF001

    @wraps(original_load := __load.method)
    def patched_load(self: ReactiveModule, *args, **kwargs):
        try:
            original_load(self, *args, **kwargs)
        finally:
            file: Path = self._ReactiveModule__file  # type: ignore
            on_dispose(lambda: logger.info("Reloading module '%s' from %s", self.__name__, _display_path(file)), str(file))

    __load.method = patched_load

    logger = getLogger("uvicorn.error")

    need_restart = True
    server = None
    wrapper = None
    finish = Event()

    async def main():
        nonlocal need_restart, server, wrapper

        async with Reloader() as reloader:
            if generations:
                from asgi_hmr import HotReload

                shared = None
                if lifespan_shared:
                    shared = getattr(import_module(shared_module), shared_attr)
                    if not isinstance(shared, Callable):
                        raise BadParameter(f"{lifespan_shared} must be an ASGI lifespan callable", param_hint="--lifespan-shared")
                wrapper = HotReload(
                    reloader.app,
                    lifespan_shared=shared,
                    lifespan_overlap=lifespan_overlap,
                    startup_timeout=startup_timeout,
                    shutdown_timeout=shutdown_timeout,
                    drain_timeout=drain_timeout,
                )
            # Refresh subscriptions must outlive retiring generations. Keep lifespan on
            # HotReload so it sees the app's own state, failures and full shutdown.
            serving = _with_refresh(wrapper) if wrapper is not None and refresh else wrapper
            while need_restart:
                need_restart = False
                with reloader.error_filter:
                    await reloader.ready.wait()
                    _Server, Config = lazy_import_from_uvicorn()  # noqa: N806
                    server = _Server(
                        Config(
                            serving or reloader.app,
                            host,
                            port,
                            env_file=env_file,
                            log_level=log_level,
                            lifespan="on" if generations else "auto",
                            # Generation mode owns the deadline above, avoiding
                            # Uvicorn's unconditional second task cancellation.
                            timeout_graceful_shutdown=None,
                        )
                    )
                    try:
                        try:
                            await server.serve()
                            # Uvicorn 0.24 serves directly, without the _serve hook.
                            await server.finish_early_shutdown()
                        finally:
                            main_loop_started.clear()
                            if wrapper is not None and not server.force_exit:
                                # startup.failed wakes Uvicorn before retained cleanup
                                # returns. Newer Uvicorn raises SystemExit here, so
                                # preserve ordered cleanup on both return and error.
                                await wrapper.shutdown()
                    except KeyboardInterrupt:
                        break
                    finally:
                        finish.set()
                        finish.clear()
                        server = None

    run(main())

    __load.method = original_load


def _display_path(path: str | Path):
    p = Path(path).resolve()
    try:
        return f"'{p.relative_to(Path.cwd())}'"
    except ValueError:
        return f"'{p}'"


NOTE = """
When you enable the `--refresh` flag, it means you want to use the `fastapi-reloader` package to enable automatic HTML page refreshing.
This behavior differs from Uvicorn's built-in `--reload` functionality.

Server reloading is a core feature of `uvicorn-hmr` and is always active, regardless of whether the `--refresh` flag is set.
The `--refresh` flag specifically controls auto-refreshing of HTML pages, a feature not available in Uvicorn.

If you don't need HTML page auto-refreshing, simply omit the `--refresh` flag.
If you do want this feature, ensure that `fastapi-reloader` is installed by running: `pip install fastapi-reloader` or `pip install uvicorn-hmr[all]`.
"""


def _try_patch(app):
    try:
        from fastapi_reloader import patch_for_auto_reloading

        return patch_for_auto_reloading(app)

    except ImportError:
        secho(NOTE, fg="red")
        raise


def _refresh_target(app):
    from copy import copy

    try:
        from fastapi_reloader.patcher import FLAG, INJECTION
        from starlette.applications import Starlette
        from starlette.datastructures import MutableHeaders
        from starlette.middleware import Middleware
    except ImportError:
        secho(NOTE, fg="red")
        raise

    # BaseHTTPMiddleware would run the handler in another task and complete interrupted streams.
    def inject(app):
        async def handle(scope, receive, send):
            injecting = False

            async def forward(message):
                nonlocal injecting
                if message["type"] == "http.response.start" and scope["method"] == "GET" and not scope.get(FLAG) and message["status"] not in {204, 205, 206, 304}:
                    message = {**message, "headers": list(message.get("headers", ()))}
                    headers = MutableHeaders(raw=message["headers"])
                    if "html" in headers.get("content-type", "") and headers.get("content-encoding", "identity") == "identity":
                        injecting = scope[FLAG] = True
                        del headers["content-length"], headers["transfer-encoding"]
                elif injecting and message["type"] == "http.response.body" and not message.get("more_body"):
                    message = {**message, "body": bytes(message.get("body", b"")) + INJECTION}
                await send(message)

            await app(scope, receive, forward)

        return handle

    if not isinstance(app, Starlette):
        return inject(app)
    # Install inside compression, with a separate middleware stack for each generation.
    target = copy(app)
    target.user_middleware = [*app.user_middleware, Middleware(inject)]
    target.middleware_stack = None
    if "build_middleware_stack" in vars(app):
        # Instrumentation can capture the original bound builder in a closure.
        # Give that synchronous call the generation's middleware only while it runs.
        def build_stack():
            original = app.user_middleware
            app.user_middleware = target.user_middleware
            try:
                return app.build_middleware_stack()
            finally:
                app.user_middleware = original

        target.build_middleware_stack = build_stack
    return target


def _with_refresh(app):
    from fastapi_reloader import reloader_route_middleware

    http = reloader_route_middleware(app)

    async def dispatch(scope, receive, send):
        target = http if scope["type"] == "http" else app
        await target(scope, receive, send)

    return dispatch


def _try_refresh():
    try:
        from fastapi_reloader import send_reload_signal

        send_reload_signal()
    except ImportError:
        secho(NOTE, fg="red")
        raise


if __name__ == "__main__":
    app()
