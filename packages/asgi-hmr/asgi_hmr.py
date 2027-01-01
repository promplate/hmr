"""An asyncio ASGI3 application switcher, independent of the protocol server.

Generations own application calls and lifespans, not Python module namespaces.
Module globals, monkey patches and ``on_dispose`` remain process-wide HMR state.
Applications must support lifespan and cooperate with cancellation. A task which
ignores cancellation keeps its generation's resources alive until it returns.
"""

# Internal lifecycle objects share ownership fields; protocol timeout arguments
# bound handshakes without implicitly awaiting cancellation-resistant tasks.
# ruff: noqa: ASYNC109, SLF001

import asyncio
import sys
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, MutableMapping
from contextlib import suppress
from contextvars import Context as TaskContext
from contextvars import copy_context
from dataclasses import dataclass, field
from logging import getLogger
from math import isfinite
from typing import Any

from reactivity.context import Context
from reactivity.hmr.core import HMR_CONTEXT

type Scope = MutableMapping[str, Any]
type Message = MutableMapping[str, Any]
type Receive = Callable[[], Awaitable[Message]]
type Send = Callable[[Message], Awaitable[None]]
type ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

logger = getLogger(__name__)


def _create_task(coroutine: Coroutine, *, name: str, context: TaskContext | None = None):
    # Reload is usually evaluated inside an AsyncDerived. A copied ContextVar
    # still points at its mutable dependency stack; lifespans must not inherit it.
    context = copy_context() if context is None else context.copy()
    context.run(HMR_CONTEXT.async_execution_context.set, Context([], [], HMR_CONTEXT.async_execution_context))
    return asyncio.create_task(coroutine, name=name, context=context)


class LifespanError(RuntimeError):
    """An application failed or did not complete a lifespan handshake."""


class _Lifespan:
    def __init__(self, app: ASGIApp, scope: Scope, state: dict[str, Any], context: TaskContext | None, on_failure: Callable[[BaseException], None]):
        self.app = app
        self.scope = {**scope, "state": state}
        self.incoming: asyncio.Queue[Message] = asyncio.Queue(1)
        self.outgoing: asyncio.Queue[Message] = asyncio.Queue(1)
        self.task: asyncio.Task[None] | None = None
        self.phase = "startup"
        self.started = False
        self.stopping = False
        self.context = context
        self.on_failure = on_failure
        self.error: BaseException | None = None
        self.startup_cause: BaseException | None = None

    def done(self, task: asyncio.Task):
        if not task.cancelled():
            task.exception()
        self.failure()

    def failure(self):
        # Task callbacks run on a later loop turn. Admission must also inspect
        # task.done() directly so it cannot use resources in that interval.
        if self.error is None and self.started and not self.stopping and self.task is not None and self.task.done():
            error = None if self.task.cancelled() else self.task.exception()
            self.error = error or LifespanError("Application lifespan exited while serving requests")
            self.on_failure(self.error)
            logger.error("Application lifespan exited while serving requests", exc_info=self.error)
        return self.error

    def result(self):
        assert self.task is not None
        if self.task.cancelled():
            raise LifespanError("Application lifespan was cancelled")
        return self.task.result()

    async def send(self, message: Message):
        message_type = message["type"]
        if message_type == "lifespan.startup.failed" and not self.stopping:
            # Starlette reports the failure inside its except block and then re-raises it.
            # After we cancel startup, that exception can be a failure to release resources.
            self.startup_cause = sys.exception()
        if message_type in {f"lifespan.{self.phase}.complete", f"lifespan.{self.phase}.failed"}:
            await self.outgoing.put(message)
            return

        error = LifespanError(f"Unexpected lifespan message: {message_type}")
        if message_type in {"lifespan.shutdown.complete", "lifespan.shutdown.failed"} and not self.stopping:
            # Outer middleware can keep the task alive after the app's resources have closed.
            if message_type == "lifespan.shutdown.failed":
                error = LifespanError(message.get("message") or "Application lifespan failed before shutdown")
            if self.error is None:
                self.error = error
                self.on_failure(error)
                logger.error("Application lifespan failed before shutdown: %s", error)
        raise error

    async def exchange(self, phase: str, timeout: float):
        assert self.task is not None
        self.phase = phase
        self.incoming.put_nowait({"type": f"lifespan.{phase}"})
        response = _create_task(self.outgoing.get(), name="hmr lifespan response", context=self.context)
        try:
            done, _ = await asyncio.wait((response, self.task), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if response not in done:
                if self.task in done:
                    self.result()
                    raise LifespanError(f"Application exited before lifespan.{phase}.complete")
                raise TimeoutError(f"ASGI lifespan {phase} exceeded {timeout:g}s")
            message = response.result()
            if message["type"] != f"lifespan.{phase}.complete":
                raise LifespanError(message.get("message") or f"ASGI lifespan {phase} failed")
            if phase == "startup" and self.task.done():
                self.result()
                raise LifespanError("Application exited immediately after lifespan startup")
        finally:
            response.cancel()
            with suppress(asyncio.CancelledError):
                await response

    async def run(self):
        # Evaluate the callable inside its owned task, including synchronous
        # failures from a malformed app binding or a callable returning an awaitable.
        await self.app(self.scope, self.incoming.get, self.send)

    async def start(self, timeout: float):
        self.task = _create_task(self.run(), name="hmr lifespan", context=self.context)
        self.task.add_done_callback(self.done, context=self.task.get_context().copy())
        await self.exchange("startup", timeout)
        # A failure can arrive before this task consumes the startup acknowledgement.
        if self.error is not None:
            raise self.error
        self.started = True

    async def cancel(self, timeout: float):
        """Request cancellation without wait_for's unbounded cancellation wait."""
        self.stopping = True
        assert self.task is not None
        self.task.cancel()
        done, _ = await asyncio.wait((self.task,), timeout=timeout)
        if done:
            with suppress(asyncio.CancelledError, Exception):
                self.task.result()
        return bool(done)

    async def finish(self, timeout: float):
        self.failure()
        self.stopping = True
        assert self.task is not None
        try:
            if self.task.done():
                self.result()
                raise LifespanError("Application lifespan exited before shutdown")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            await self.exchange("shutdown", timeout)
            done, _ = await asyncio.wait((self.task,), timeout=max(0, deadline - loop.time()))
            if not done:
                raise TimeoutError(f"ASGI lifespan did not return after shutdown within {timeout:g}s")
            self.result()
        except (Exception, asyncio.CancelledError) as error:
            if not await self.cancel(timeout):
                logger.exception("Lifespan ignored cancellation; retaining its resources until it returns")
                with suppress(asyncio.CancelledError, Exception):
                    await self.task
            cleanup_error = None if self.task.cancelled() else self.task.exception()
            if cleanup_error is not None and cleanup_error is not error:
                logger.error("Application lifespan shutdown cleanup failed", exc_info=cleanup_error)
            raise


@dataclass(eq=False)
class _Call:
    kind: str
    send_raw: Send
    task: asyncio.Task | None = None
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False
    expired: bool = False
    finished: bool = False

    async def send(self, message: Message):
        async with self.send_lock:
            closing_websocket = self.kind == "websocket" and message["type"] == "websocket.close"
            if self.finished or self.closed or (self.expired and not closing_websocket):
                raise OSError("ASGI generation has expired")
            await self.send_raw(message)
            if closing_websocket:
                self.closed = True

    def expire(self):
        # The server and generation share this flag. Task.cancelling() also counts
        # unrelated cancellations and can be reset by a handler doing cleanup.
        if not self.finished and not self.expired:
            self.expired = True
            if self.task is not None:
                self.task.cancel()

    async def finish(self, timeout: float):
        self.finished = True
        if self.expired and self.kind == "websocket" and not self.closed:
            # Cancelling first releases a stalled send and lets the handler send its own close.
            try:
                async with asyncio.timeout(timeout), self.send_lock:
                    if not self.closed:
                        await self.send_raw({"type": "websocket.close", "code": 1012})
            except (TimeoutError, OSError, RuntimeError):
                # The peer may have disconnected or the close handshake may have timed out.
                pass
            except Exception:
                logger.exception("Failed to close an expired WebSocket")


@dataclass(eq=False)
class Generation:
    """One app object and the scopes which have already selected it."""

    number: int
    app: ASGIApp
    state: dict[str, Any]
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    error: BaseException | None = None
    _calls: set[_Call] = field(default_factory=set, repr=False)
    _idle: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _lifespan: _Lifespan | None = field(default=None, repr=False)

    def __post_init__(self):
        self._idle.set()

    @property
    def active(self):
        return len(self._calls)


class HotReload:
    """Keep a stable ASGI app while replacing its request generations.

    The app's ordinary lifespan runs for every generation. ``lifespan_shared``
    is an optional separate ASGI lifespan app, started once for this wrapper's
    event loop and stopped after every generation. Its state is shallow-copied
    into each generation; request state is a shallow copy of that generation.

    By default, ``reload`` starts a candidate before draining the old generation,
    preserving the current app on startup failure. ``lifespan_overlap=False``
    instead drains and closes every prior generation before candidate startup.
    New scopes are rejected during that gap; failure leaves no current app until
    a later reload succeeds. Neither mode can undo imports or global side effects.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        lifespan_shared: ASGIApp | None = None,
        lifespan_context: TaskContext | None = None,
        lifespan_overlap: bool = True,
        startup_timeout: float = 30.0,
        shutdown_timeout: float = 30.0,
        drain_timeout: float = 30.0,
    ):
        if not all(isfinite(value) and value > 0 for value in (startup_timeout, shutdown_timeout)) or not isfinite(drain_timeout) or drain_timeout < 0:
            raise ValueError("Lifespan timeouts must be finite and positive; drain_timeout must be finite and nonnegative")
        self.app = app
        self.lifespan_shared = lifespan_shared
        self.lifespan_overlap = lifespan_overlap
        self._context = None if lifespan_context is None else lifespan_context.copy()
        self.startup_timeout = startup_timeout
        self.shutdown_timeout = shutdown_timeout
        self.drain_timeout = drain_timeout
        self.current: Generation | None = None
        self._retired: set[Generation] = set()
        self._drains: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()
        self._shared: _Lifespan | None = None
        self._shared_started = False
        self._shared_startup_error: BaseException | None = None
        self._shared_state: dict[str, Any] = {}
        self._scope: Scope = {}
        self._sequence = 0
        self._started = False
        self._initialized = False
        self._closing = False
        self._shutdown_task: asyncio.Task | None = None
        self._cleanup_errors: deque[str] = deque(maxlen=16)

    @property
    def retired(self):
        return tuple(sorted(self._retired, key=lambda generation: generation.number))

    def _schedule(self, generation: Generation, *, startup_error: BaseException | None = None):
        self._retired.add(generation)
        task = _create_task(self._drain(generation, startup_error=startup_error), name=f"hmr drain {generation.number}", context=self._context)
        self._drains.add(task)
        task.add_done_callback(self._drains.discard, context=task.get_context().copy())

    async def _prepare(self, app: ASGIApp):
        self._sequence += 1
        generation = Generation(self._sequence, app, self._shared_state.copy())
        lifecycle = generation._lifespan = _Lifespan(app, self._scope, generation.state, self._context, lambda error: setattr(generation, "error", error))
        try:
            await lifecycle.start(self.startup_timeout)
        except (Exception, asyncio.CancelledError) as error:
            # Cleanup stays tracked even if broken user code ignores cancellation.
            self._schedule(generation, startup_error=error)
            if not await lifecycle.cancel(self.shutdown_timeout):
                logger.exception("Failed generation %s ignored cancellation; retaining its lifespan", generation.number)
            raise
        return generation

    async def reload(self, app: ASGIApp):
        """Select a candidate after startup, optionally closing prior apps first."""
        if not self.lifespan_overlap:
            caller = asyncio.current_task()
            generations = self.retired + ((self.current,) if self.current is not None else ())
            if any(call.task is caller for generation in generations for call in generation._calls):
                # Check before taking the lock: another reload may already own
                # it while waiting for this request to return.
                raise RuntimeError("A serial reload cannot be awaited from an active application scope")
            del generations
        async with self._lock:
            if self._closing or not self._initialized:
                raise RuntimeError("HotReload is not serving requests")
            if self._shared is not None and self._shared.failure() is not None:
                raise LifespanError("Shared lifespan is no longer available")
            if not self.lifespan_overlap:
                if self.current is not None:
                    self._schedule(self.current)
                    self.current = None
                if self._drains:
                    # wait() does not cancel the owned drains if this caller is
                    # cancelled. A later reload must still await their cleanup.
                    await asyncio.wait(tuple(self._drains))
                if self._retired or self._cleanup_errors:
                    raise LifespanError("Previous generation cleanup did not complete successfully; restart required")
                if self._closing:
                    raise RuntimeError("HotReload shut down while draining generations")
                if self._shared is not None and self._shared.failure() is not None:
                    raise LifespanError("Shared lifespan exited while draining generations")
            generation = await self._prepare(app)
            if self._closing:
                self._schedule(generation)
                raise RuntimeError("HotReload shut down during candidate startup")
            if self._shared is not None and self._shared.failure() is not None:
                self._schedule(generation)
                raise LifespanError("Shared lifespan exited during candidate startup")
            previous, self.current = self.current, generation
            self.app = app
            if previous is not None:
                self._schedule(previous)
            return generation

    async def _drain(self, generation: Generation, *, startup_error: BaseException | None = None):
        lifecycle = generation._lifespan
        assert lifecycle is not None and lifecycle.task is not None
        try:
            if startup_error is not None:
                # Cancellation already requested by _prepare; never start a failed
                # app's shutdown protocol or release shared resources underneath it.
                await asyncio.wait((lifecycle.task,))
                cleanup_error = None if lifecycle.task.cancelled() else lifecycle.task.exception()
                if cleanup_error is not None and cleanup_error is not startup_error and cleanup_error is not lifecycle.startup_cause:
                    raise cleanup_error
                return
            try:
                async with asyncio.timeout(self.drain_timeout):
                    await generation._idle.wait()
            except TimeoutError:
                for call in tuple(generation._calls):
                    call.expire()
                try:
                    async with asyncio.timeout(self.shutdown_timeout):
                        await generation._idle.wait()
                except TimeoutError:
                    logger.exception("Generation %s drain timed out after cancellation. Retaining resources until all scopes finish (%s remaining)", generation.number, generation.active)
                    await generation._idle.wait()
            await lifecycle.finish(self.shutdown_timeout)
        except Exception as error:
            generation.error = error
            self._cleanup_errors.append(f"Generation {generation.number}: {error}"[:1024])
            phase = "startup cleanup" if startup_error is not None else "shutdown"
            logger.exception("Generation %s lifespan %s failed", generation.number, phase)
        finally:
            # A server cancellation must not pretend live scopes have drained.
            if not generation.active and lifecycle.task.done():
                generation.closed.set()
                self._retired.discard(generation)

    def stop_accepting(self):
        """Close scope/reload admission before a server starts its request wait."""
        self._closing = True

    def _start_shutdown(self):
        self.stop_accepting()
        if self._shutdown_task is None:
            self._shutdown_task = _create_task(self._shutdown_all(), name="hmr shutdown", context=self._context)
            self._shutdown_task.add_done_callback(lambda task: None if task.cancelled() else task.exception(), context=self._shutdown_task.get_context().copy())
        return self._shutdown_task

    async def shutdown(self):
        """Idempotently drain generations, then finish the shared lifespan."""
        await asyncio.shield(self._start_shutdown())

    def _shared_failed(self, error: BaseException):
        for generation in self.retired + ((self.current,) if self.current is not None else ()):
            generation.error = error

    async def _shutdown_all(self):
        async with self._lock:
            self._closing = True
            if self.current is not None:
                self._schedule(self.current)
                self.current = None
        if self._drains:
            await asyncio.gather(*tuple(self._drains))
        if self._shared is not None and self._shared.task is not None:
            if self._shared_started:
                try:
                    await self._shared.finish(self.shutdown_timeout)
                except Exception as error:
                    logger.exception("Shared lifespan shutdown failed")
                    if not self._cleanup_errors:
                        raise
                    self._cleanup_errors.append(f"Shared lifespan: {error}"[:1024])
            else:
                await asyncio.wait((self._shared.task,))
                cleanup_error = None if self._shared.task.cancelled() else self._shared.task.exception()
                if cleanup_error is not None and cleanup_error is not self._shared_startup_error and cleanup_error is not self._shared.startup_cause:
                    self._cleanup_errors.append(f"Shared lifespan: {cleanup_error}"[:1024])
                    logger.error("Shared lifespan startup cleanup failed", exc_info=cleanup_error)
                self._shared_startup_error = None
        if self._cleanup_errors:
            raise LifespanError("; ".join(self._cleanup_errors))

    async def _lifespan(self, scope: Scope, receive: Receive, send: Send):
        if self._started:
            raise RuntimeError("A HotReload wrapper supports one lifespan on one event loop")
        self._started = True
        self._scope = {**scope, "type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.0"}}
        self._shared_state = dict(scope.get("state", {}))
        message = await receive()
        if message["type"] != "lifespan.startup":
            raise LifespanError("Expected lifespan.startup")
        try:
            async with self._lock:
                if self.lifespan_shared is not None and not self._closing:
                    self._shared = _Lifespan(self.lifespan_shared, self._scope, self._shared_state, self._context, self._shared_failed)
                    try:
                        await self._shared.start(self.startup_timeout)
                        self._shared_started = True
                    except (Exception, asyncio.CancelledError) as error:
                        self._shared_startup_error = error
                        await self._shared.cancel(self.shutdown_timeout)
                        raise
                if self._closing:
                    raise LifespanError("HotReload shut down before starting the first generation")
                generation = await self._prepare(self.app)
                if self._closing:
                    self._schedule(generation)
                    raise LifespanError("HotReload shut down during initial startup")
                if self._shared is not None and self._shared.failure() is not None:
                    self._schedule(generation)
                    raise LifespanError("Shared lifespan exited during initial startup")
                self.current = generation
                self._initialized = True
                # The outer lifespan waits until server shutdown; do not keep
                # its first generation alive after the current pointer changes.
                del generation
        except Exception as error:
            cleanup = self._start_shutdown()
            # Report the failure before any unbounded retention wait. The owned
            # cleanup task still keeps shared resources alive until apps return.
            await send({"type": "lifespan.startup.failed", "message": str(error)})
            with suppress(Exception):
                await asyncio.shield(cleanup)
            return
        except asyncio.CancelledError:
            await self.shutdown()
            raise
        try:
            await send({"type": "lifespan.startup.complete"})
            message = await receive()
            if message["type"] != "lifespan.shutdown":
                raise LifespanError("Expected lifespan.shutdown")
            self._initialized = False
            await self.shutdown()
        except Exception as error:
            with suppress(Exception):
                await self.shutdown()
            await send({"type": "lifespan.shutdown.failed", "message": str(error)})
        except asyncio.CancelledError:
            await self.shutdown()
            raise
        else:
            await send({"type": "lifespan.shutdown.complete"})

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "lifespan":
            await self._lifespan(scope, receive, send)
            return
        if scope["type"] not in {"http", "websocket"}:
            raise ValueError(f"Unsupported ASGI scope: {scope['type']}")
        generation = self.current
        if not self._initialized:
            raise RuntimeError("HotReload is not serving requests")
        failure = self._shared.failure() if self._shared is not None else None
        if generation is not None:
            assert generation._lifespan is not None
            if failure is None:
                failure = generation._lifespan.failure()
            if failure is not None:
                generation.error = failure
        # Uvicorn can dispatch an already queued request while closing its listener.
        if self._closing or generation is None or failure is not None:
            if scope["type"] == "http":
                await send({"type": "http.response.start", "status": 503, "headers": [(b"content-length", b"0")]})
                await send({"type": "http.response.body", "body": b""})
            else:
                await send({"type": "websocket.close", "code": 1012})
            return
        # Servers shallow-copy lifespan state. Apply only request-local changes over the
        # generation so an inherited value cannot mask a newer one from startup.
        state = generation.state.copy()
        if "state" in scope:
            inherited = self._scope.get("state", {})
            incoming = scope["state"]
            for key in inherited.keys() - incoming.keys():
                state.pop(key, None)
            for key, value in incoming.items():
                if key not in inherited or inherited[key] is not value:
                    state[key] = value

        call = _Call(scope["type"], send)
        # No await between selection and registration: a swap cannot miss a scope.
        generation._calls.add(call)
        generation._idle.clear()

        async def receive_message():
            message = await receive()
            if message["type"] == "websocket.disconnect":
                call.closed = True
            return message

        async def serve():
            call.task = asyncio.current_task()
            try:
                if not call.expired:
                    await generation.app({**scope, "state": state}, receive_message, call.send)
            finally:
                try:
                    await call.finish(self.shutdown_timeout)
                finally:
                    generation._calls.discard(call)
                    if not generation.active:
                        generation._idle.set()

        # A protocol server may cancel its request task independently of a drain.
        # Relay either deadline once so a later one cannot interrupt handler cleanup.
        handler = asyncio.create_task(serve())
        try:
            await asyncio.shield(handler)
        except asyncio.CancelledError:
            if not handler.done():
                call.expire()
                await asyncio.shield(handler)
            raise
