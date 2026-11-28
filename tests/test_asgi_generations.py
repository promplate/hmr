"""Generation ownership exercised through real HTTP, SSE and WebSocket sockets."""

import asyncio
import json
import os
import socket
import unittest
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar

import httpx
import uvicorn
from anyio import create_task_group
from asgi_hmr import HotReload, LifespanError
from reactivity.hmr.core import HMR_CONTEXT
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed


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


if __name__ == "__main__":
    unittest.main()
