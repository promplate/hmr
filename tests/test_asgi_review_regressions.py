"""Regression cases for transport failures and lifecycle cleanup accounting."""

import asyncio
import gc
import unittest
import weakref
from contextlib import asynccontextmanager, suppress
from contextvars import Context, ContextVar

from asgi_hmr import HotReload


class Application:
    def __init__(self, *, shutdown_ack_delay=0.0, shutdown_return_delay=0.0, fail_shutdown=False):
        self.shutdown_ack_delay = shutdown_ack_delay
        self.shutdown_return_delay = shutdown_return_delay
        self.fail_shutdown = fail_shutdown
        self.shutdown_started = asyncio.Event()
        self.shutdown_acknowledged = asyncio.Event()
        self.stopped = asyncio.Event()
        self.request_started = asyncio.Event()
        self.request_finished = asyncio.Event()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            message = await receive()
            assert message["type"] == "lifespan.startup"
            await send({"type": "lifespan.startup.complete"})
            try:
                message = await receive()
                assert message["type"] == "lifespan.shutdown"
                self.shutdown_started.set()
                if self.shutdown_ack_delay:
                    await asyncio.sleep(self.shutdown_ack_delay)
                if self.fail_shutdown:
                    raise RuntimeError("generation cleanup failed")
                await send({"type": "lifespan.shutdown.complete"})
                self.shutdown_acknowledged.set()
                if self.shutdown_return_delay:
                    await asyncio.sleep(self.shutdown_return_delay)
            finally:
                self.stopped.set()
        else:
            message = await receive()
            assert message["type"] == "websocket.connect"
            await send({"type": "websocket.accept"})
            self.request_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.request_finished.set()


@asynccontextmanager
async def lifespan(wrapper):
    incoming = asyncio.Queue()
    outgoing = asyncio.Queue()
    task = asyncio.create_task(wrapper({"type": "lifespan", "state": {}}, incoming.get, outgoing.put))
    # Wake the receiver if the wrapper exits before sending a protocol reply.
    task.add_done_callback(outgoing.put_nowait)

    async def response(phase: str):
        message = await asyncio.wait_for(outgoing.get(), 5)
        if message is task:
            task.result()
            raise AssertionError(f"Lifespan exited without a {phase} response")
        return message

    incoming.put_nowait({"type": "lifespan.startup"})
    try:
        message = await response("startup")
        assert message["type"] == "lifespan.startup.complete", message
    except (Exception, asyncio.CancelledError):
        # A failed startup ends the protocol. Bound cleanup if the task suppresses cancellation.
        task.cancel()
        cleanup = asyncio.gather(task, return_exceptions=True)
        await asyncio.wait((cleanup,), timeout=5)
        raise
    try:
        yield wrapper
    finally:
        incoming.put_nowait({"type": "lifespan.shutdown"})
        message = await response("shutdown")
        assert message["type"] in {"lifespan.shutdown.complete", "lifespan.shutdown.failed"}
        await asyncio.wait_for(task, 5)


class CleanupRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_lifespan_reports_the_wrapper_error(self):
        wrapper = HotReload(Application())
        async with lifespan(wrapper):
            with self.assertRaisesRegex(RuntimeError, "one lifespan"):
                async with lifespan(wrapper):
                    self.fail("Second lifespan started")

    async def test_initial_startup_cannot_commit_after_shutdown(self):
        async def check(shutdown_first):
            entered, release = asyncio.Event(), asyncio.Event()
            first, shared = Application(), Application()

            async def delayed(scope, receive, send):
                entered.set()
                await release.wait()
                await first(scope, receive, send)

            wrapper = HotReload(delayed, lifespan_shared=shared)
            incoming, outgoing = asyncio.Queue(), asyncio.Queue()
            incoming.put_nowait({"type": "lifespan.startup"})
            if shutdown_first:
                await wrapper.shutdown()
            task = asyncio.create_task(wrapper({"type": "lifespan"}, incoming.get, outgoing.put))
            try:
                if not shutdown_first:
                    await asyncio.wait_for(entered.wait(), 2)
                    wrapper.stop_accepting()
                release.set()
                self.assertEqual((await asyncio.wait_for(outgoing.get(), 2))["type"], "lifespan.startup.failed")
                await asyncio.wait_for(task, 2)
                self.assertIsNone(wrapper.current)
                self.assertEqual(entered.is_set(), not shutdown_first)
                self.assertEqual(first.stopped.is_set(), not shutdown_first)
                self.assertEqual(shared.stopped.is_set(), not shutdown_first)
            finally:
                release.set()
                incoming.put_nowait({"type": "lifespan.shutdown"})
                await asyncio.wait_for(task, 2)

        for shutdown_first in (True, False):
            with self.subTest(shutdown_first=shutdown_first):
                await check(shutdown_first)

    async def test_failed_shutdown_reports_a_separate_cleanup_error(self):
        async def app(_scope, receive, send):
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.failed", "message": "shutdown rejected"})
            try:
                await asyncio.Event().wait()
            finally:
                raise RuntimeError("pool cleanup failed")

        with self.assertLogs("asgi_hmr", "ERROR") as logs:
            async with lifespan(HotReload(app)) as wrapper:
                generation = wrapper.current
                assert generation is not None
        self.assertEqual(str(generation.error), "shutdown rejected")
        self.assertIn("RuntimeError: pool cleanup failed", "\n".join(logs.output))

    async def test_unexpected_websocket_close_error_still_finishes_generation(self):
        first = Application()
        wrapper = HotReload(first, drain_timeout=0, shutdown_timeout=1)

        async def receive():
            return {"type": "websocket.connect"}

        async def send(message):
            if message["type"] == "websocket.close":
                raise ValueError("transport close failed")

        async with lifespan(wrapper):
            old = wrapper.current
            assert old is not None
            request = asyncio.create_task(wrapper({"type": "websocket"}, receive, send))
            try:
                await asyncio.wait_for(first.request_started.wait(), 5)
                with self.assertLogs("asgi_hmr", "ERROR") as logs:
                    await wrapper.reload(Application())
                    await asyncio.wait_for(old.closed.wait(), 5)
                self.assertIn("ValueError: transport close failed", "\n".join(logs.output))
                self.assertEqual(old.active, 0)
                self.assertTrue(first.request_finished.is_set())
                self.assertTrue(first.stopped.is_set())
                self.assertNotIn(old, wrapper.retired)
                self.assertTrue(request.cancelled())
            finally:
                request.cancel()
                with suppress(asyncio.CancelledError):
                    await request

    async def test_cancelled_websocket_can_close_after_a_stalled_write(self):
        first = Application()
        writing = asyncio.Event()
        delivered = []
        blocked_write = {"type": "websocket.send", "text": "busy"}
        close = {"type": "websocket.close", "code": 1012, "reason": "reloading"}

        async def app(scope, receive, send):
            if scope["type"] == "lifespan":
                await first(scope, receive, send)
                return
            await receive()
            await send({"type": "websocket.accept"})
            try:
                await send(blocked_write)
            except asyncio.CancelledError:
                with self.assertRaises(OSError):
                    await send({"type": "websocket.send", "text": "late"})
                await send(close)
                with self.assertRaises(OSError):
                    await send(close)

        async def transport_send(message):
            if message == blocked_write:
                writing.set()
                await asyncio.Event().wait()
            delivered.append(message)

        incoming = asyncio.Queue()
        incoming.put_nowait({"type": "websocket.connect"})
        async with lifespan(HotReload(app, drain_timeout=0, shutdown_timeout=0.05)) as wrapper, asyncio.timeout(5), asyncio.TaskGroup() as sockets:
            sockets.create_task(wrapper({"type": "websocket"}, incoming.get, transport_send))
            await writing.wait()
            await wrapper.reload(Application())
        self.assertEqual(delivered, [{"type": "websocket.accept"}, close])

    async def test_forced_websocket_close_preserves_connection_context(self):
        wrapper = HotReload(Application(), drain_timeout=0, lifespan_context=Context())
        connection = ContextVar("connection", default="outside")
        accepted = asyncio.Queue()
        closes = {}

        async def receive():
            return {"type": "websocket.connect"}

        async def open_socket(name):
            connection.set(name)

            async def send(message):
                if message["type"] == "websocket.accept":
                    accepted.put_nowait(name)
                elif message["type"] == "websocket.close":
                    closes[name] = (connection.get(), message["code"])

            await wrapper({"type": "websocket"}, receive, send)

        async with lifespan(wrapper), asyncio.timeout(5), asyncio.TaskGroup() as sockets:
            sockets.create_task(open_socket("one"))
            sockets.create_task(open_socket("two"))
            await accepted.get()
            await accepted.get()
            await wrapper.reload(Application())
        self.assertEqual(closes, {"one": ("one", 1012), "two": ("two", 1012)})

    async def test_shutdown_ack_and_task_return_share_one_deadline(self):
        # Each wait fits separately; their sum exceeds the configured deadline.
        first = Application(shutdown_ack_delay=0.15, shutdown_return_delay=0.15)
        wrapper = HotReload(first, shutdown_timeout=0.25)
        async with lifespan(wrapper):
            old = wrapper.current
            assert old is not None
            with self.assertLogs("asgi_hmr", "ERROR"):
                await wrapper.reload(Application())
                await asyncio.wait_for(first.shutdown_started.wait(), 5)
                started = asyncio.get_running_loop().time()
                await asyncio.wait_for(old.closed.wait(), 5)
                elapsed = asyncio.get_running_loop().time() - started
            self.assertTrue(first.shutdown_acknowledged.is_set())
            self.assertTrue(first.stopped.is_set())
            self.assertIsInstance(old.error, TimeoutError)
            # Only a broad upper bound: loaded CI runners may resume us late.
            self.assertLess(elapsed, 2)

    async def test_cleanup_error_does_not_keep_retired_generation_alive(self):
        wrapper = HotReload(Application(fail_shutdown=True))
        async with lifespan(wrapper):
            old = wrapper.current
            assert old is not None
            reference = weakref.ref(old)
            # Do not capture LogRecords here: their exc_info would itself keep
            # the generation reachable through the shutdown traceback.
            await wrapper.reload(Application())
            await asyncio.wait_for(old.closed.wait(), 5)
            self.assertIsInstance(old.error, RuntimeError)
            del old
            await asyncio.sleep(0)  # let the completed drain's callbacks run
            gc.collect()
            self.assertIsNone(reference())


if __name__ == "__main__":
    unittest.main()
