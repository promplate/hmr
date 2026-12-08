"""Generation ownership exercised through real HTTP, SSE and WebSocket sockets."""

import asyncio
import json
import os
import socket
import unittest
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from contextvars import Context, ContextVar

import httpx
import uvicorn
from anyio import create_task_group
from asgi_hmr import HotReload, LifespanError
from reactivity.hmr.core import HMR_CONTEXT
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus


class Application:
    """Use instance bindings so the protocol tests do not imply module isolation."""

    def __init__(self, version, startup="complete", cleanup=None):
        self.version = version
        self.startup = startup
        self.cleanup = cleanup
        self.resource = {"version": version, "closed": False}
        self.startups = self.shutdowns = 0
        self.starting = asyncio.Event()
        self.finished = asyncio.Event()

    def payload(self, scope):
        state = scope["state"]
        resource = state["generation"]
        assert not resource["closed"], "generation resource closed before scope completed"
        shared = state.get("shared", {})
        assert not shared.get("closed", False), "shared resource closed before scope completed"
        return {
            "version": self.version,
            "state_version": resource["version"],
            "tick": shared.get("tick", 0),
            "pid": os.getpid(),
            "port": scope["server"][1],
            "request_seen": "request_local" in state,
        }

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            message = await receive()
            assert message["type"] == "lifespan.startup"
            self.startups += 1
            self.starting.set()
            scope["state"]["generation"] = self.resource
            try:
                if self.startup == "failed":
                    await send({"type": "lifespan.startup.failed", "message": "candidate failed"})
                    return
                if self.startup == "raise":
                    raise ValueError("candidate crashed")
                if self.startup == "blocked":
                    await asyncio.Event().wait()
                await send({"type": "lifespan.startup.complete"})
                message = await receive()
                assert message["type"] == "lifespan.shutdown"
                self.shutdowns += 1
                await send({"type": "lifespan.shutdown.complete"})
            finally:
                self.resource["closed"] = True
                self.finished.set()
        elif scope["type"] == "websocket":
            message = await receive()
            assert message["type"] == "websocket.connect"
            await send({"type": "websocket.accept"})
            while (message := await receive())["type"] != "websocket.disconnect":
                await send({"type": "websocket.send", "text": json.dumps({**self.payload(scope), "echo": message["text"]})})
        elif scope["path"] == "/events":
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
            while True:
                await send({"type": "http.response.body", "body": f"data: {json.dumps(self.payload(scope))}\n\n".encode(), "more_body": True})
                try:
                    if (await asyncio.wait_for(receive(), 0.02))["type"] == "http.disconnect":
                        return
                except TimeoutError:
                    # Emit another SSE event while the client stays connected.
                    pass
        else:
            payload = self.payload(scope)
            scope["state"]["request_local"] = True
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": json.dumps(payload).encode()})
            if self.cleanup is not None:
                await self.cleanup.wait()


class SharedLifespan:
    def __init__(self):
        self.resource = {"tick": 0, "closed": False}
        self.startups = self.shutdowns = 0

    async def __call__(self, scope, receive, send):
        message = await receive()
        assert message["type"] == "lifespan.startup"
        self.startups += 1
        scope["state"]["shared"] = self.resource
        try:
            await send({"type": "lifespan.startup.complete"})
            message = await receive()
            assert message["type"] == "lifespan.shutdown"
            self.shutdowns += 1
            await send({"type": "lifespan.shutdown.complete"})
        finally:
            self.resource["closed"] = True


async def eventually(predicate):
    async with asyncio.timeout(5):
        while not predicate():  # noqa: ASYNC110 - Uvicorn exposes a flag, not an event.
            await asyncio.sleep(0.01)


async def sse_event(lines, tick):
    async with asyncio.timeout(5):
        async for line in lines:
            if line.startswith("data: "):
                payload = json.loads(line[6:])
                if payload["tick"] == tick:
                    return payload
    raise AssertionError("SSE ended before the expected event")


@asynccontextmanager
async def running(app, **options):
    wrapper = HotReload(app, **options)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(wrapper, host="127.0.0.1", port=port, lifespan="on", access_log=False, log_level="critical", timeout_graceful_shutdown=1))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        await eventually(lambda: server.started or serving.done())
        if serving.done():
            await serving
            raise AssertionError("server exited before startup")
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5) as client:
            yield wrapper, client, f"ws://127.0.0.1:{port}", server
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(serving, 5)
        finally:
            listener.close()


class GenerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_failure_is_reported_before_noncooperative_cleanup_finishes(self):
        async def check(shared_failure):
            cancelled, release = asyncio.Event(), asyncio.Event()
            shared = SharedLifespan()

            async def failing(_scope, receive, _send):
                await receive()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    await release.wait()

            wrapper = HotReload(
                Application("not started") if shared_failure else failing,
                lifespan_shared=failing if shared_failure else shared,
                startup_timeout=0.03,
                shutdown_timeout=0.03,
            )
            incoming, outgoing = asyncio.Queue(), asyncio.Queue()
            incoming.put_nowait({"type": "lifespan.startup"})
            lifespan = asyncio.create_task(wrapper({"type": "lifespan", "state": {}}, incoming.get, outgoing.put))
            try:
                with self.assertLogs("asgi_hmr", "ERROR") if not shared_failure else nullcontext():
                    await asyncio.wait_for(cancelled.wait(), 1)
                    failure = await asyncio.wait_for(outgoing.get(), 0.3)
                self.assertEqual(failure["type"], "lifespan.startup.failed")
                self.assertIn("startup exceeded", failure["message"])
                self.assertFalse(lifespan.done())
                self.assertIsNone(wrapper.current)
                if not shared_failure:
                    self.assertEqual(len(wrapper.retired), 1)
                    self.assertEqual(shared.shutdowns, 0)
                    self.assertFalse(shared.resource["closed"])
            finally:
                release.set()
                await asyncio.wait_for(lifespan, 2)
            self.assertEqual(wrapper.retired, ())
            if not shared_failure:
                self.assertEqual(shared.shutdowns, 1)

        for shared_failure in (False, True):
            with self.subTest(shared_failure=shared_failure):
                await check(shared_failure)

    async def test_stop_accepting_rejects_new_scopes_while_existing_calls_finish(self):
        async with running(Application("one")) as (wrapper, client, ws_url, _), connect(ws_url) as existing:
            self.assertEqual((await client.get("/")).status_code, 200)
            wrapper.stop_accepting()
            self.assertEqual((await client.get("/")).status_code, 503)
            with self.assertRaises(InvalidStatus) as rejected:
                async with connect(ws_url):
                    self.fail("WebSocket entered a closing generation")
            self.assertEqual(rejected.exception.response.status_code, 403)
            await existing.send("still open")
            self.assertEqual(json.loads(await existing.recv())["echo"], "still open")

    async def test_unexpected_generation_exit_rejects_scopes_and_allows_recovery(self):
        async def check(raises):
            exit_lifespan, ended = asyncio.Event(), asyncio.Event()
            first = Application("one")
            entered_scopes = []

            async def failing(scope, receive, send):
                if scope["type"] != "lifespan":
                    entered_scopes.append(scope["type"])
                    await first(scope, receive, send)
                    return
                await receive()
                scope["state"]["generation"] = first.resource
                await send({"type": "lifespan.startup.complete"})
                await exit_lifespan.wait()
                first.resource["closed"] = True
                ended.set()
                if raises:
                    raise RuntimeError("generation lifespan crashed")

            with self.assertLogs("asgi_hmr", "ERROR"):
                async with running(failing) as (wrapper, client, ws_url, _):
                    generation = wrapper.current
                    assert generation is not None
                    self.assertEqual((await client.get("/")).status_code, 200)
                    exit_lifespan.set()
                    await ended.wait()
                    # This waiter is queued before the task's done callback.
                    self.assertIsNone(generation.error)
                    messages = []

                    async def send(message):
                        messages.append(message)

                    await wrapper({"type": "http"}, asyncio.Queue().get, send)
                    self.assertEqual(messages[0]["status"], 503)
                    self.assertIsNotNone(generation.error)
                    self.assertEqual((await client.get("/")).status_code, 503)
                    with self.assertRaises(InvalidStatus) as rejected:
                        async with connect(ws_url):
                            self.fail("WebSocket entered an unavailable generation")
                    self.assertEqual(rejected.exception.response.status_code, 403)
                    self.assertEqual(entered_scopes, ["http"])
                    await wrapper.reload(Application("recovered"))
                    self.assertEqual((await client.get("/")).json()["version"], "recovered")
                    await asyncio.wait_for(generation.closed.wait(), 2)

        for raises in (False, True):
            with self.subTest(raises=raises):
                await check(raises)

    async def test_early_shutdown_message_closes_admission_during_cleanup(self):
        async def check(shared, shutdown):
            first = Application("one")
            fail, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def failing(scope, receive, send):
                if scope["type"] != "lifespan":
                    await first(scope, receive, send)
                    return
                await receive()
                scope["state"]["generation"] = first.resource
                await send({"type": "lifespan.startup.complete"})
                await fail.wait()
                first.resource["closed"] = True
                try:
                    await send(shutdown)
                finally:
                    cleaning.set()
                    await release.wait()

            with self.assertLogs("asgi_hmr", "ERROR"):
                async with running(first if shared else failing, lifespan_shared=failing if shared else None) as (wrapper, client, ws_url, _):
                    self.assertEqual((await client.get("/")).status_code, 200)
                    fail.set()
                    try:
                        await asyncio.wait_for(cleaning.wait(), 2)
                        self.assertEqual((await client.get("/")).status_code, 503)
                        with self.assertRaises(InvalidStatus) as rejected:
                            async with connect(ws_url):
                                self.fail("WebSocket entered a failed lifespan")
                        self.assertEqual(rejected.exception.response.status_code, 403)
                        if shared:
                            with self.assertRaisesRegex(LifespanError, "Shared lifespan is no longer available"):
                                await wrapper.reload(Application("two"))
                        else:
                            await wrapper.reload(Application("two"))
                            self.assertEqual((await client.get("/")).json()["version"], "two")
                    finally:
                        release.set()

        for shutdown in ({"type": "lifespan.shutdown.complete"}, {"type": "lifespan.shutdown.failed", "message": "pool unavailable"}):
            for shared in (False, True):
                with self.subTest(shared=shared, message=shutdown["type"]):
                    await check(shared, shutdown)

    async def test_failure_after_startup_ack_rejects_the_candidate(self):
        release = asyncio.Event()

        async def candidate(_scope, receive, send):
            await receive()
            await send({"type": "lifespan.startup.complete"})
            try:
                await send({"type": "lifespan.shutdown.failed", "message": "candidate pool closed"})
            finally:
                await release.wait()

        with self.assertLogs("asgi_hmr", "ERROR"):
            async with running(Application("one")) as (wrapper, client, _, _):
                try:
                    with self.assertRaisesRegex(LifespanError, "candidate pool closed"):
                        await wrapper.reload(candidate)
                    self.assertEqual((await client.get("/")).json()["version"], "one")
                finally:
                    release.set()

    async def test_unexpected_retired_lifespan_exit_keeps_current_serving(self):
        exit_lifespan, ended = asyncio.Event(), asyncio.Event()
        first = Application("one")

        async def failing(scope, receive, send):
            if scope["type"] != "lifespan":
                await first(scope, receive, send)
                return
            await receive()
            scope["state"]["generation"] = first.resource
            await send({"type": "lifespan.startup.complete"})
            await exit_lifespan.wait()
            first.resource["closed"] = True
            ended.set()
            raise RuntimeError("retired lifespan crashed")

        with self.assertLogs("asgi_hmr", "ERROR"):
            async with running(failing) as (wrapper, client, ws_url, _):
                retired = wrapper.current
                assert retired is not None
                async with connect(ws_url) as websocket:
                    await websocket.send("before")
                    await websocket.recv()
                    current = await wrapper.reload(Application("two"))
                    exit_lifespan.set()
                    await ended.wait()
                    self.assertEqual((await client.get("/")).json()["version"], "two")
                    self.assertIs(wrapper.current, current)
                    self.assertIsNone(current.error)
                    self.assertIsNotNone(retired.error)
                await asyncio.wait_for(retired.closed.wait(), 2)

    async def test_shared_lifespan_exit_rejects_requests_and_pending_reload(self):
        async def check(raises):
            exit_lifespan, ended = asyncio.Event(), asyncio.Event()
            candidate_entered, candidate_release = asyncio.Event(), asyncio.Event()
            candidate = Application("candidate")

            async def shared(_scope, receive, send):
                await receive()
                await send({"type": "lifespan.startup.complete"})
                await exit_lifespan.wait()
                ended.set()
                if raises:
                    raise RuntimeError("shared lifespan crashed")

            async def delayed(scope, receive, send):
                candidate_entered.set()
                await candidate_release.wait()
                await candidate(scope, receive, send)

            with self.assertLogs("asgi_hmr", "ERROR"):
                async with running(Application("one"), lifespan_shared=shared) as (wrapper, client, _, _):
                    current = wrapper.current
                    assert current is not None
                    reloading = asyncio.create_task(wrapper.reload(delayed))
                    try:
                        await candidate_entered.wait()
                        exit_lifespan.set()
                        await ended.wait()
                        self.assertEqual((await client.get("/")).status_code, 503)
                        self.assertIsNotNone(current.error)
                        candidate_release.set()
                        with self.assertRaisesRegex(LifespanError, "Shared lifespan exited during candidate startup"):
                            await reloading
                        self.assertIs(wrapper.current, current)
                        await asyncio.wait_for(candidate.finished.wait(), 2)
                        with self.assertRaisesRegex(LifespanError, "Shared lifespan is no longer available"):
                            await wrapper.reload(Application("never starts"))
                    finally:
                        candidate_release.set()
                        await asyncio.gather(reloading, return_exceptions=True)

        for raises in (False, True):
            with self.subTest(raises=raises):
                await check(raises)

    async def test_shared_lifespan_exit_during_initial_startup_reports_failure(self):
        exit_shared, first_entered, first_release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        first = Application("one")

        async def shared(_scope, receive, send):
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await exit_shared.wait()

        async def delayed(scope, receive, send):
            first_entered.set()
            await first_release.wait()
            await first(scope, receive, send)

        wrapper = HotReload(delayed, lifespan_shared=shared)
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        incoming.put_nowait({"type": "lifespan.startup"})
        with self.assertLogs("asgi_hmr", "ERROR"):
            lifespan = asyncio.create_task(wrapper({"type": "lifespan", "state": {}}, incoming.get, outgoing.put))
            try:
                await asyncio.wait_for(first_entered.wait(), 2)
                exit_shared.set()
                first_release.set()
                self.assertEqual((await asyncio.wait_for(outgoing.get(), 2))["type"], "lifespan.startup.failed")
                await asyncio.wait_for(lifespan, 2)
                self.assertIsNone(wrapper.current)
                self.assertEqual(first.shutdowns, 1)
            finally:
                first_release.set()
                exit_shared.set()
                await asyncio.gather(lifespan, return_exceptions=True)

    async def test_startup_failure_replies_and_releases_shared_resources(self):
        async def startup_failure(wrapper):
            messages = []

            async def receive():
                return {"type": "lifespan.startup"}

            async def send(message):
                messages.append(message)

            await asyncio.wait_for(wrapper({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send), 2)
            self.assertEqual([message["type"] for message in messages], ["lifespan.startup.failed"])
            self.assertIsNone(wrapper.current)

        for mode in ("failed", "raise"):
            with self.subTest(shared_startup=mode):
                first = Application("never started")
                shared = Application("shared", startup=mode)
                await startup_failure(HotReload(first, lifespan_shared=shared))
                self.assertEqual(first.startups, 0)
                self.assertTrue(shared.finished.is_set())
        shared = SharedLifespan()
        first = Application("failed", startup="failed")
        await startup_failure(HotReload(first, lifespan_shared=shared))
        self.assertEqual((shared.startups, shared.shutdowns), (1, 1))
        self.assertTrue(shared.resource["closed"])
        self.assertTrue(first.finished.is_set())

    async def test_lifespan_does_not_inherit_reload_tracking_but_preserves_user_context(self):
        trigger = HMR_CONTEXT.signal(0)
        lifespan_signal = HMR_CONTEXT.signal(0)
        marker = ContextVar("generation test marker", default="missing")
        observed = []
        candidate = Application("two")

        async def app(scope, receive, send):
            if scope["type"] == "lifespan":
                observed.append(marker.get())
                previous = lifespan_signal.get()
                assert isinstance(previous, int)
                lifespan_signal.set(previous + 1)
                # Entering and exiting a task group must happen in the same task.
                async with create_task_group():
                    await candidate(scope, receive, send)
            else:
                await candidate(scope, receive, send)

        async with running(Application("one")) as (wrapper, client, _, _):

            @HMR_CONTEXT.async_derived
            async def reload_app():
                trigger.get()
                return await wrapper.reload(app)

            token = marker.set("preserved")
            try:
                generation = await reload_app()
                self.assertEqual(observed, ["preserved"])
                self.assertNotIn(lifespan_signal, reload_app.dependencies)
                self.assertEqual(set(reload_app.dependencies), {trigger})
                self.assertFalse(reload_app.dirty)
                self.assertIs(await reload_app(), generation)
                self.assertEqual(candidate.startups, 1)
                self.assertEqual((await client.get("/")).json()["version"], "two")
            finally:
                reload_app.dispose()
                marker.reset(token)
        self.assertEqual(candidate.shutdowns, 1)
        self.assertTrue(generation.closed.is_set())
        self.assertIsNone(generation.error)

    async def test_explicit_lifespan_context_does_not_inherit_request_identity(self):
        principal = ContextVar("request principal", default="missing")
        context = Context()
        context.run(principal.set, "application")
        observed = []
        first, next_app = Application("one"), Application("two")

        async def candidate(scope, receive, send):
            if scope["type"] == "lifespan":
                observed.append(principal.get())
                principal.set("generation")

                async def child():
                    observed.append(principal.get())

                async with create_task_group() as group:
                    group.start_soon(child)
                    await next_app(scope, receive, send)
            else:
                await next_app(scope, receive, send)

        async def app(scope, receive, send):
            if scope["type"] == "http":
                token = principal.set("request tenant")
                try:
                    await wrapper.reload(candidate)
                    self.assertEqual(principal.get(), "request tenant")
                finally:
                    principal.reset(token)
            await first(scope, receive, send)

        async with running(app, lifespan_context=context) as (wrapper, client, _, _):
            # Mutating the caller's Context after construction cannot replace the
            # wrapper's trusted baseline, and each lifecycle gets its own copy.
            context.run(principal.set, "later mutation")
            self.assertEqual((await client.get("/reload")).status_code, 200)
            self.assertEqual(observed, ["application", "generation"])
            self.assertEqual(principal.get(), "missing")
            self.assertEqual((await client.get("/")).json()["version"], "two")

    async def test_real_connections_survive_multiple_swaps_and_drain_independently(self):
        shared = SharedLifespan()
        first = Application("one")
        apps = [first]
        async with running(first, lifespan_shared=shared) as (wrapper, client, ws_url, server):
            old = wrapper.current
            assert old is not None
            async with client.stream("GET", "/events") as stream:
                lines = stream.aiter_lines()
                initial = await sse_event(lines, 0)
                self.assertEqual(initial["version"], "one")
                async with connect(ws_url) as websocket:
                    await websocket.send("before")
                    self.assertEqual(json.loads(await websocket.recv())["echo"], "before")
                    self.assertEqual(old.active, 2)
                    previous = None
                    for tick, version in enumerate(("two", "three", "four"), 1):
                        app = Application(version)
                        apps.append(app)
                        current = await wrapper.reload(app)
                        self.assertIs(wrapper.current, current)
                        if previous is not None:
                            await asyncio.wait_for(previous.closed.wait(), 5)
                        previous = current
                        shared.resource["tick"] = tick
                        for _ in range(2):
                            response = (await client.get("/")).json()
                            self.assertEqual(response["version"], version)
                            self.assertEqual(response["state_version"], version)
                            self.assertFalse(response["request_seen"])
                            self.assertEqual((response["pid"], response["port"]), (initial["pid"], initial["port"]))
                        await websocket.send(version)
                        response = json.loads(await websocket.recv())
                        self.assertEqual((response["version"], response["state_version"], response["tick"]), ("one", "one", tick))
                        streamed = await sse_event(lines, tick)
                        self.assertEqual((streamed["version"], streamed["state_version"]), ("one", "one"))
                        async with connect(ws_url) as new_websocket:
                            await new_websocket.send("new")
                            self.assertEqual(json.loads(await new_websocket.recv())["version"], version)
                        self.assertEqual(first.shutdowns, 0)
                        self.assertFalse(first.resource["closed"])
                        self.assertTrue(server.started)
                        self.assertFalse(server.should_exit)
                await eventually(lambda: old.active == 1)
                self.assertFalse(old.closed.is_set())
            await asyncio.wait_for(old.closed.wait(), 5)
            self.assertEqual(old.active, 0)
            self.assertEqual(first.shutdowns, 1)
            self.assertEqual((shared.startups, shared.shutdowns), (1, 0))
            self.assertFalse(shared.resource["closed"])
        self.assertEqual((shared.startups, shared.shutdowns), (1, 1))
        self.assertTrue(all(app.resource["closed"] for app in apps))
        self.assertEqual([app.shutdowns for app in apps], [1, 1, 1, 1])

    async def test_failed_crashed_and_timed_out_startup_keep_the_old_connection(self):
        first = Application("one")
        async with running(first, startup_timeout=0.08) as (wrapper, client, ws_url, _):
            old = wrapper.current
            assert old is not None
            async with connect(ws_url) as websocket:
                for mode, error in (("failed", LifespanError), ("raise", ValueError), ("blocked", TimeoutError)):
                    candidate = Application(mode, startup=mode)
                    with self.assertRaises(error):
                        await wrapper.reload(candidate)
                    await asyncio.wait_for(candidate.finished.wait(), 5)
                    self.assertIs(wrapper.current, old)
                    self.assertFalse(first.resource["closed"])
                    self.assertEqual((await client.get("/")).json()["version"], "one")
                    await websocket.send(mode)
                    self.assertEqual(json.loads(await websocket.recv())["version"], "one")
                await eventually(lambda: not wrapper.retired)
                before = asyncio.all_tasks()
                with self.assertRaises(TypeError):
                    await wrapper.reload(None)  # type: ignore - intentionally invalid application binding
                await eventually(lambda: not wrapper.retired)
                self.assertIs(wrapper.current, old)
                self.assertEqual(asyncio.all_tasks() - before, set())
                await wrapper.reload(Application("recovered"))
                self.assertEqual((await client.get("/")).json()["version"], "recovered")
                await websocket.send("after recovery")
                self.assertEqual(json.loads(await websocket.recv())["version"], "one")
            await asyncio.wait_for(old.closed.wait(), 5)

    async def test_failed_start_reports_a_separate_cleanup_error(self):
        async def candidate(_scope, receive, send):
            await receive()
            await send({"type": "lifespan.startup.failed", "message": "candidate rejected"})
            try:
                await asyncio.Event().wait()
            finally:
                raise RuntimeError("rollback failed")

        async with running(Application("one")) as (wrapper, client, _, _):
            with self.assertLogs("asgi_hmr", "ERROR") as logs:
                with self.assertRaisesRegex(LifespanError, "candidate rejected"):
                    await wrapper.reload(candidate)
                await eventually(lambda: not wrapper.retired)
            self.assertIn("RuntimeError: rollback failed", "\n".join(logs.output))
            self.assertEqual((await client.get("/")).json()["version"], "one")

    async def test_shared_failed_start_reports_a_separate_cleanup_error(self):
        async def shared(_scope, receive, send):
            await receive()
            await send({"type": "lifespan.startup.failed", "message": "shared rejected"})
            try:
                await asyncio.Event().wait()
            finally:
                raise RuntimeError("shared rollback failed")

        first = Application("never starts")
        wrapper = HotReload(first, lifespan_shared=shared)
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        incoming.put_nowait({"type": "lifespan.startup"})
        with self.assertLogs("asgi_hmr", "ERROR") as logs:
            await asyncio.wait_for(wrapper({"type": "lifespan", "state": {}}, incoming.get, outgoing.put), 2)
        failure = outgoing.get_nowait()
        self.assertEqual(failure, {"type": "lifespan.startup.failed", "message": "shared rejected"})
        self.assertIn("RuntimeError: shared rollback failed", "\n".join(logs.output))
        self.assertEqual(first.startups, 0)
        with self.assertRaisesRegex(LifespanError, "shared rollback failed"):
            await wrapper.shutdown()

    async def test_initial_startup_failure_reports_both_cleanup_errors(self):
        async def first(_scope, receive, send):
            await receive()
            await send({"type": "lifespan.startup.failed", "message": "app unavailable"})
            raise RuntimeError("initial rollback failed")

        async def shared(_scope, receive, send):
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            raise OSError("shared pool close failed")

        wrapper = HotReload(first, lifespan_shared=shared)
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        incoming.put_nowait({"type": "lifespan.startup"})
        with self.assertLogs("asgi_hmr", "ERROR") as logs:
            await asyncio.wait_for(wrapper({"type": "lifespan"}, incoming.get, outgoing.put), 2)
        self.assertEqual(outgoing.get_nowait(), {"type": "lifespan.startup.failed", "message": "app unavailable"})
        output = "\n".join(logs.output)
        self.assertIn("OSError: shared pool close failed", output)
        self.assertIn("Generation 1 lifespan startup cleanup failed", output)
        with self.assertRaisesRegex(LifespanError, "initial rollback failed.*shared pool close failed"):
            await wrapper.shutdown()

    async def test_two_retired_generations_drain_in_connection_close_order(self):
        apps = [Application(version) for version in ("one", "two", "three")]
        shared = SharedLifespan()
        closed_when_shared_exited = []

        async def shared_lifespan(scope, receive, send):
            await shared(scope, receive, send)
            closed_when_shared_exited.extend(app.resource["closed"] for app in apps)

        async with running(apps[0], lifespan_shared=shared_lifespan) as (wrapper, _, ws_url, _):
            first = wrapper.current
            assert first is not None
            async with connect(ws_url) as first_socket:
                await first_socket.send("first")
                await first_socket.recv()
                second = await wrapper.reload(apps[1])
                async with connect(ws_url) as second_socket:
                    await second_socket.send("second")
                    await second_socket.recv()
                    await wrapper.reload(apps[2])
                    self.assertEqual(wrapper.retired, (first, second))
                    self.assertEqual((first.active, second.active), (1, 1))
                    self.assertEqual([app.shutdowns for app in apps], [0, 0, 0])
                    await first_socket.send("third is current")
                    self.assertEqual(json.loads(await first_socket.recv())["version"], "one")
                    await second_socket.send("third is current")
                    self.assertEqual(json.loads(await second_socket.recv())["version"], "two")
                await asyncio.wait_for(second.closed.wait(), 5)
                self.assertEqual([app.shutdowns for app in apps], [0, 1, 0])
                self.assertFalse(first.closed.is_set())
                self.assertEqual(wrapper.retired, (first,))
                await first_socket.send("second already drained")
                self.assertEqual(json.loads(await first_socket.recv())["version"], "one")
            await asyncio.wait_for(first.closed.wait(), 5)
            self.assertEqual([app.shutdowns for app in apps], [1, 1, 0])
            self.assertEqual(shared.shutdowns, 0)
            self.assertEqual(wrapper.retired, ())
        self.assertEqual([app.shutdowns for app in apps], [1, 1, 1])
        self.assertEqual((shared.startups, shared.shutdowns), (1, 1))
        self.assertEqual(closed_when_shared_exited, [True, True, True])

    async def test_shutdown_during_candidate_startup_rejects_commit_and_closes_shared_last(self):
        first, candidate = Application("one"), Application("two")
        shared = SharedLifespan()
        wrapper = HotReload(first, lifespan_shared=shared)
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        entered, release, shutdown_received = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def receive():
            message = await incoming.get()
            if message["type"] == "lifespan.shutdown":
                shutdown_received.set()
            return message

        async def delayed(scope, receive, send):
            entered.set()
            await release.wait()
            await candidate(scope, receive, send)

        lifespan = asyncio.create_task(wrapper({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, outgoing.put))
        tasks: list[asyncio.Task] = [lifespan]
        try:
            async with asyncio.timeout(5):
                incoming.put_nowait({"type": "lifespan.startup"})
                self.assertEqual((await outgoing.get())["type"], "lifespan.startup.complete")
                reloading = asyncio.create_task(wrapper.reload(delayed))
                tasks.append(reloading)
                await entered.wait()
                incoming.put_nowait({"type": "lifespan.shutdown"})
                await shutdown_received.wait()
                with self.assertRaisesRegex(RuntimeError, "not serving"):
                    await wrapper({"type": "http"}, receive, outgoing.put)
                release.set()
                with self.assertRaisesRegex(RuntimeError, "shut down during candidate startup"):
                    await reloading
                self.assertEqual((await outgoing.get())["type"], "lifespan.shutdown.complete")
                await lifespan
                self.assertIsNone(wrapper.current)
                self.assertEqual(wrapper.retired, ())
                self.assertEqual((first.shutdowns, candidate.shutdowns, shared.shutdowns), (1, 1, 1))
                self.assertTrue(first.resource["closed"] and candidate.resource["closed"] and shared.resource["closed"])
        finally:
            release.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_cancelled_candidate_is_cleaned_up_before_another_reload(self):
        first = Application("one")
        candidate = Application("cancelled", startup="blocked")
        async with running(first) as (wrapper, client, _, _):
            old = wrapper.current
            assert old is not None
            reloading = asyncio.create_task(wrapper.reload(candidate))
            try:
                await asyncio.wait_for(candidate.starting.wait(), 5)
                reloading.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await reloading
                await asyncio.wait_for(candidate.finished.wait(), 5)
                self.assertIs(wrapper.current, old)
                self.assertEqual((await client.get("/")).json()["version"], "one")
                await wrapper.reload(Application("two"))
                self.assertEqual((await client.get("/")).json()["version"], "two")
            finally:
                reloading.cancel()
                with suppress(asyncio.CancelledError):
                    await reloading

    async def test_deadline_closes_websocket_with_1012_and_aborts_partial_sse(self):
        first = Application("one")
        async with running(first, drain_timeout=0.15) as (wrapper, client, ws_url, _):
            old = wrapper.current
            assert old is not None
            async with client.stream("GET", "/events") as stream, connect(ws_url) as websocket:
                lines = stream.aiter_lines()
                await sse_event(lines, 0)
                await websocket.send("accepted")
                await websocket.recv()
                await wrapper.reload(Application("two"))
                with self.assertRaises(ConnectionClosed) as closed:
                    await asyncio.wait_for(websocket.recv(), 5)
                assert closed.exception.rcvd is not None
                self.assertEqual(closed.exception.rcvd.code, 1012)
                # A canceled partially sent HTTP response must not become a clean EOF.
                with self.assertRaises(httpx.RemoteProtocolError):
                    async with asyncio.timeout(5):
                        async for _ in lines:
                            pass
            await asyncio.wait_for(old.closed.wait(), 5)
            self.assertEqual(old.active, 0)
            self.assertEqual(first.shutdowns, 1)
            self.assertEqual((await client.get("/")).json()["version"], "two")

    async def test_count_covers_cleanup_after_the_http_response_is_sent(self):
        cleanup = asyncio.Event()
        first = Application("one", cleanup=cleanup)
        async with running(first) as (wrapper, client, _, _):
            old = wrapper.current
            assert old is not None
            try:
                self.assertEqual((await client.get("/")).json()["version"], "one")
                self.assertEqual(old.active, 1)
                await wrapper.reload(Application("two"))
                self.assertEqual((await client.get("/")).json()["version"], "two")
                self.assertEqual(old.active, 1)
                self.assertEqual(first.shutdowns, 0)
                self.assertFalse(first.resource["closed"])
                cleanup.set()
                await asyncio.wait_for(old.closed.wait(), 5)
                self.assertEqual(old.active, 0)
                self.assertEqual(first.shutdowns, 1)
            finally:
                cleanup.set()


class SerialGenerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_serial_reload_drains_sockets_and_full_lifespan_before_startup(self):
        first, second, third = (Application(version) for version in ("one", "two", "three"))
        shared = SharedLifespan()
        cleanup_entered, cleanup_release = asyncio.Event(), asyncio.Event()
        owner = None
        events = []

        def exclusive(app, *, hold_cleanup=False):
            async def bound(scope, receive, send):
                nonlocal owner
                if scope["type"] != "lifespan":
                    await app(scope, receive, send)
                    return
                self.assertIsNone(owner, "candidate startup overlapped prior cleanup")
                owner = app.version
                events.append(("startup", owner))
                try:
                    await app(scope, receive, send)
                    if hold_cleanup:
                        # The inner app has already sent shutdown.complete. Its
                        # enclosing cleanup still owns the exclusive resource.
                        cleanup_entered.set()
                        await cleanup_release.wait()
                finally:
                    events.append(("cleanup", app.version))
                    owner = None

            return bound

        async with running(exclusive(first, hold_cleanup=True), lifespan_shared=shared, lifespan_overlap=False) as (wrapper, client, ws_url, server):
            initial = (await client.get("/")).json()
            old = wrapper.current
            assert old is not None
            async with AsyncExitStack() as connections:
                websocket = await connections.enter_async_context(connect(ws_url))
                stream = await connections.enter_async_context(client.stream("GET", "/events"))
                lines = stream.aiter_lines()
                await sse_event(lines, 0)
                reloading = asyncio.create_task(wrapper.reload(exclusive(second)))
                try:
                    await eventually(lambda: wrapper.current is None)
                    self.assertEqual(old.active, 2)
                    self.assertEqual(second.startups, 0)
                    self.assertEqual((await client.get("/")).status_code, 503)
                    with self.assertRaises(InvalidStatus) as rejected:
                        async with connect(ws_url):
                            self.fail("WebSocket accepted during serial reload")
                    self.assertEqual(rejected.exception.response.status_code, 403)
                    await websocket.send("still alive")
                    self.assertEqual(json.loads(await websocket.recv())["version"], "one")
                    shared.resource["tick"] = 1
                    self.assertEqual((await sse_event(lines, 1))["version"], "one")
                    await connections.aclose()
                    await asyncio.wait_for(cleanup_entered.wait(), 2)
                    self.assertEqual(first.shutdowns, 1)
                    self.assertEqual(old.active, 0)
                    self.assertFalse(old.closed.is_set())
                    self.assertEqual(owner, "one")
                    self.assertEqual(second.startups, 0)
                    cleanup_release.set()
                    await asyncio.wait_for(reloading, 2)
                finally:
                    cleanup_release.set()
                    await connections.aclose()
                    await asyncio.wait_for(reloading, 5)
            response = (await client.get("/")).json()
            self.assertEqual(response["version"], "two")
            self.assertEqual((response["pid"], response["port"]), (initial["pid"], initial["port"]))
            self.assertFalse(server.should_exit)
            await wrapper.reload(exclusive(third))
            self.assertEqual((await client.get("/")).json()["version"], "three")
            self.assertEqual(events, [("startup", "one"), ("cleanup", "one"), ("startup", "two"), ("cleanup", "two"), ("startup", "three")])
            self.assertEqual((shared.startups, shared.shutdowns), (1, 0))
        self.assertIsNone(owner)
        self.assertEqual(shared.shutdowns, 1)

    async def test_serial_failed_start_leaves_a_gap_and_later_reload_recovers(self):
        first = Application("one")
        async with running(first, lifespan_overlap=False) as (wrapper, client, _, _):
            for mode in ("failed", "raise"):
                with self.subTest(startup=mode):
                    candidate = Application("bad", startup=mode)
                    with self.assertRaises((LifespanError, ValueError)):
                        await wrapper.reload(candidate)
                    self.assertIsNone(wrapper.current)
                    self.assertEqual((await client.get("/")).status_code, 503)
                    self.assertTrue(candidate.finished.is_set())
                    self.assertEqual(first.shutdowns, 1)
                    await wrapper.reload(Application("recovered"))
                    self.assertEqual((await client.get("/")).json()["version"], "recovered")

    async def test_serial_cancelled_reload_retains_owned_cleanup_before_retry(self):
        cleanup_entered, cleanup_release = asyncio.Event(), asyncio.Event()
        first, never_started, retry = Application("one"), Application("cancelled"), Application("retry")

        async def held(scope, receive, send):
            await first(scope, receive, send)
            if scope["type"] == "lifespan":
                cleanup_entered.set()
                await cleanup_release.wait()

        async with running(held, lifespan_overlap=False) as (wrapper, client, _, _):
            reloading = asyncio.create_task(wrapper.reload(never_started))
            retrying = None
            try:
                await asyncio.wait_for(cleanup_entered.wait(), 2)
                reloading.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await reloading
                self.assertEqual(never_started.startups, 0)
                self.assertEqual((await client.get("/")).status_code, 503)
                retrying = asyncio.create_task(wrapper.reload(retry))
                await asyncio.sleep(0)
                self.assertFalse(retrying.done())
                self.assertEqual(retry.startups, 0)
                self.assertEqual(len(wrapper.retired), 1)
                cleanup_release.set()
                await asyncio.wait_for(retrying, 2)
                self.assertEqual((await client.get("/")).json()["version"], "retry")
            finally:
                cleanup_release.set()
                await asyncio.gather(reloading, *(task for task in (retrying,) if task is not None), return_exceptions=True)

    async def test_serial_retry_waits_for_failed_candidate_cleanup(self):
        cleanup_entered, cleanup_release = asyncio.Event(), asyncio.Event()
        retry = Application("retry")

        async def failed(_scope, receive, _send):
            await receive()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_entered.set()
                await cleanup_release.wait()

        async with running(Application("one"), lifespan_overlap=False, startup_timeout=0.03, shutdown_timeout=0.03) as (wrapper, client, _, _):
            retrying = None
            try:
                with self.assertLogs("asgi_hmr", "ERROR"), self.assertRaises(TimeoutError):
                    await wrapper.reload(failed)
                self.assertTrue(cleanup_entered.is_set())
                self.assertEqual((await client.get("/")).status_code, 503)
                retrying = asyncio.create_task(wrapper.reload(retry))
                await asyncio.sleep(0)
                self.assertFalse(retrying.done())
                self.assertEqual(retry.startups, 0)
                cleanup_release.set()
                await asyncio.wait_for(retrying, 2)
                self.assertEqual((await client.get("/")).json()["version"], "retry")
            finally:
                cleanup_release.set()
                if retrying is not None:
                    await asyncio.gather(retrying, return_exceptions=True)

    async def test_serial_cleanup_error_prevents_candidate_and_future_startup(self):
        candidate = Application("must not start")

        async def failed(_scope, receive, send):
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            raise RuntimeError("exclusive resource cleanup failed")

        async with running(failed, lifespan_overlap=False) as (wrapper, client, _, _):
            with self.assertLogs("asgi_hmr", "ERROR"), self.assertRaisesRegex(LifespanError, "restart required"):
                await wrapper.reload(candidate)
            with self.assertRaisesRegex(LifespanError, "restart required"):
                await wrapper.reload(candidate)
            self.assertEqual(candidate.startups, 0)
            self.assertEqual((await client.get("/")).status_code, 503)

    async def test_serial_shutdown_during_drain_prevents_candidate_startup(self):
        cleanup_entered, cleanup_release = asyncio.Event(), asyncio.Event()
        first, candidate = Application("one"), Application("must not start")
        shared = SharedLifespan()

        async def held(scope, receive, send):
            await first(scope, receive, send)
            if scope["type"] == "lifespan":
                cleanup_entered.set()
                await cleanup_release.wait()

        async with running(held, lifespan_shared=shared, lifespan_overlap=False) as (wrapper, _, _, _):
            reloading = asyncio.create_task(wrapper.reload(candidate))
            closing = None
            try:
                await asyncio.wait_for(cleanup_entered.wait(), 2)
                closing = asyncio.create_task(wrapper.shutdown())
                await asyncio.sleep(0)
                cleanup_release.set()
                with self.assertRaisesRegex(RuntimeError, "shut down while draining"):
                    await reloading
                await asyncio.wait_for(closing, 2)
                self.assertEqual(candidate.startups, 0)
                self.assertEqual((first.shutdowns, shared.shutdowns), (1, 1))
            finally:
                cleanup_release.set()
                await asyncio.gather(reloading, *(task for task in (closing,) if task is not None), return_exceptions=True)

    async def test_serial_request_cannot_wait_for_its_own_drain_even_with_reload_locked(self):
        entered, attempt_reload = asyncio.Event(), asyncio.Event()
        first, next_app, inner_candidate = Application("one"), Application("two"), Application("inner")
        rejected = []

        async def app(scope, receive, send):
            if scope["type"] == "http" and scope["path"] == "/reload":
                entered.set()
                await attempt_reload.wait()
                try:
                    await wrapper.reload(inner_candidate)
                except RuntimeError as error:
                    rejected.append(str(error))
            await first(scope, receive, send)

        async with running(app, lifespan_overlap=False) as (wrapper, client, _, _):
            attempt_reload.set()
            self.assertEqual((await client.get("/reload")).status_code, 200)
            self.assertEqual(first.shutdowns, 0)
            attempt_reload.clear()
            entered.clear()
            request = asyncio.create_task(client.get("/reload"))
            reloading = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                reloading = asyncio.create_task(wrapper.reload(next_app))
                await eventually(lambda: wrapper.current is None)
                attempt_reload.set()
                self.assertEqual((await asyncio.wait_for(request, 2)).status_code, 200)
                await asyncio.wait_for(reloading, 2)
                self.assertEqual(inner_candidate.startups, 0)
                self.assertEqual(len(rejected), 2)
                self.assertTrue(all("active application scope" in error for error in rejected))
                self.assertEqual((await client.get("/")).json()["version"], "two")
            finally:
                attempt_reload.set()
                await asyncio.gather(request, *(task for task in (reloading,) if task is not None), return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
