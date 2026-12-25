"""Exercise the actual watcher, module loader and CLI over TCP connections."""

import asyncio
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import AsyncExitStack
from pathlib import Path

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

PACKAGE = Path(__file__).resolve().parents[1] / "packages" / "uvicorn-hmr"
APP = """
import asyncio
import builtins
import json
import os
import signal
from pathlib import Path

import helper
from helper import value as bound_helper
from reactivity.hmr import on_dispose

VERSION = "__VERSION__"

class Marker:
    pass

def install(value):
    builtins.generation_patch = lambda: value
    builtins.generation_installs = getattr(builtins, "generation_installs", 0) + 1

install(VERSION)

def record(event, version):
    with Path("events.jsonl").open("a") as stream:
        stream.write(json.dumps([event, version]) + "\\n")

on_dispose(lambda version=VERSION: record("module_dispose", version))

async def shared(scope, receive, send):
    resource = {"closed": False}
    scope["state"]["shared"] = resource
    message = await receive()
    assert message["type"] == "lifespan.startup"
    record("shared_start", "shared")
    try:
        await send({"type": "lifespan.startup.complete"})
        message = await receive()
        assert message["type"] == "lifespan.shutdown"
    finally:
        resource["closed"] = True
        record("shared_stop", "shared")
    await send({"type": "lifespan.shutdown.complete"})

def make_app(version, marker, bound):
    resource = {"closed": False}

    def snapshot(scope):
        assert not resource["closed"]
        assert not scope["state"]["shared"]["closed"]
        return {
            "captured": version, "global": VERSION,
            "helper_captured": bound(), "helper_live": helper.value(),
            "same_class": marker is Marker,
            "patch": builtins.generation_patch(),
            "installs": builtins.generation_installs, "pid": os.getpid(),
            "port": scope["server"][1],
            "shared_id": id(scope["state"]["shared"]),
        }

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            message = await receive()
            assert message["type"] == "lifespan.startup"
            lock_path = Path("generation.lock")
            lock = lock_path.open("x") if Path("require-exclusive-lifespan").exists() else None
            record("start", version)
            try:
                if version == "slow":
                    while not Path("release-slow").exists():
                        await asyncio.sleep(0.02)
                if version == "bad":
                    await send({"type": "lifespan.startup.failed", "message": "candidate rejected"})
                    return
                if version == "fail_cleanup":
                    await send({"type": "lifespan.startup.failed", "message": "initial startup rejected"})
                    await asyncio.Future()
                if version == "signal_on_ack":
                    signal.raise_signal(signal.SIGTERM)
                    await asyncio.sleep(0)  # Older Uvicorn versions handle the signal on the event loop.
                await send({"type": "lifespan.startup.complete"})
                message = await receive()
                assert message["type"] == "lifespan.shutdown"
            finally:
                if version == "fail_cleanup":
                    record("startup_cleanup_start", version)
                    while not Path("release-cleanup").exists():
                        await asyncio.sleep(0.02)
                    assert not scope["state"]["shared"]["closed"]
                resource["closed"] = True
                if lock is not None:
                    lock.close()
                    lock_path.unlink()
                record("stop", version)
                if version == "fail_cleanup" and Path("fail-rollback").exists():
                    raise RuntimeError("rollback flush failed")
            await send({"type": "lifespan.shutdown.complete"})
        elif scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.accept"})
            try:
                while (message := await receive())["type"] != "websocket.disconnect":
                    await send({"type": "websocket.send", "text": json.dumps(snapshot(scope))})
            finally:
                record("ws_exit", version)
        elif scope["path"] in {"/hold", "/cleanup"}:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"waiting", "more_body": True})
            record("request_start", version)
            try:
                while not Path("release-handler").exists():
                    await asyncio.sleep(0.02)
            finally:
                if scope["path"] == "/cleanup":
                    record("request_cleanup_start", version)
                    try:
                        while not Path("release-cleanup").exists():
                            await asyncio.sleep(0.02)
                        snapshot(scope)
                        record("request_cleanup_done", version)
                    except asyncio.CancelledError:
                        record("request_cleanup_interrupted", version)
                        raise
                record("request_exit", version)
            await send({"type": "http.response.body", "body": b"done"})
        elif scope["path"] == "/events":
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
            try:
                while True:
                    await send({"type": "http.response.body", "body": ("data: " + json.dumps(snapshot(scope)) + "\\n\\n").encode(), "more_body": True})
                    try:
                        if (await asyncio.wait_for(receive(), 0.05))["type"] == "http.disconnect":
                            return
                    except TimeoutError:
                        pass
            except OSError:
                pass
            finally:
                record("sse_exit", version)
        elif scope["path"] == "/events/final-on-cancel":
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
            await send({"type": "http.response.body", "body": b"data: ready\\n\\n", "more_body": True})
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                try:
                    await send({"type": "http.response.body", "body": b"data: final\\n\\n", "more_body": False})
                except OSError:
                    record("sse_final_rejected", version)
            finally:
                record("sse_exit", version)
        else:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": json.dumps(snapshot(scope)).encode()})

    return app

app = make_app(VERSION, Marker, bound_helper)
"""


class GenerationCLITestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.write_app("one")
        self.write_source("helper.py", 'def value(captured="h1"): return captured\n')
        self.log = (self.root / "server.log").open("w+")
        self.addCleanup(self.log.close)

    async def start_server(self, *, wait_started=True, drain_timeout=20, shutdown_timeout: float = 2, lifespan_shared="main:shared", lifespan_overlap=True):
        self.process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "uvicorn_hmr",
            "main:app",
            "--generations",
            *(() if lifespan_overlap else ("--no-lifespan-overlap",)),
            "--lifespan-shared",
            lifespan_shared,
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--startup-timeout",
            "5",
            "--shutdown-timeout",
            str(shutdown_timeout),
            "--drain-timeout",
            str(drain_timeout),
            cwd=self.root,
            env={**os.environ, "PYTHONPATH": str(PACKAGE), "NO_HMR_DAEMON": "1"},
            stdout=self.log,
            stderr=self.log,
        )
        self.addAsyncCleanup(self.stop)
        if not wait_started:
            return
        await self.until(lambda: "Uvicorn running on " in self.logs())
        self.url = self.logs().split("Uvicorn running on ", 1)[1].split()[0]
        self.client = httpx.AsyncClient(base_url=self.url, timeout=3, trust_env=False)
        self.addAsyncCleanup(self.client.aclose)
        self.original = await self.response("one")

    def logs(self):
        return re.sub(r"\x1b\[[0-9;]*m", "", (self.root / "server.log").read_text())

    def records(self):
        path = self.root / "events.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    async def until(self, predicate):
        async with asyncio.timeout(15):
            while not (result := predicate()):
                if self.process.returncode is not None:
                    self.fail(self.logs())
                await asyncio.sleep(0.02)
            return result

    def write_app(self, version):
        self.write_source("main.py", APP.replace("__VERSION__", version))

    def write_source(self, name, source):
        path = self.root / name
        previous = int(path.stat().st_mtime) if path.exists() else None
        path.write_text(source)
        if previous is not None and int(path.stat().st_mtime) <= previous:
            # Polling watchers compare modification times in whole seconds.
            os.utime(path, (previous + 1, previous + 1))

    async def response(self, version):
        async with asyncio.timeout(15):
            while True:
                response = await self.client.get("/")
                if response.status_code == 503:
                    await asyncio.sleep(0.03)
                    continue
                response.raise_for_status()
                data = response.json()
                if data["captured"] == version:
                    return data
                await asyncio.sleep(0.03)

    async def ws_snapshot(self, ws):
        await ws.send("snapshot")
        async with asyncio.timeout(3):
            return json.loads(await ws.recv())

    async def sse_snapshot(self, lines, version):
        async with asyncio.timeout(5):
            async for line in lines:
                if line.startswith("data: ") and (data := json.loads(line[6:]))["global"] == version:
                    return data
        raise AssertionError("SSE ended before the expected update")

    async def stop(self):
        if self.process.returncode is None:
            (self.root / "release-slow").touch()
            (self.root / "release-handler").touch()
            (self.root / "release-cleanup").touch()
            if sys.platform == "win32":
                # Windows venv launchers may own a separate interpreter child.
                killer = await asyncio.create_subprocess_exec("taskkill", "/PID", str(self.process.pid), "/T", "/F", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                await killer.wait()
            else:
                self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 8)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()
                self.fail(self.logs())


class GenerationOptionTests(unittest.TestCase):
    def test_lifespan_overlap_opt_out_requires_generation_mode(self):
        from typer.testing import CliRunner
        from uvicorn_hmr import app

        result = CliRunner().invoke(app, ["main:app", "--no-lifespan-overlap"], env={"FORCE_COLOR": "1"})
        self.assertEqual(result.exit_code, 2)
        output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
        self.assertIn("--no-lifespan-overlap requires --generations", output)


class SerialWatcherGenerationTests(GenerationCLITestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        (self.root / "require-exclusive-lifespan").touch()
        await self.start_server(lifespan_overlap=False)

    async def test_existing_scopes_drain_before_next_startup_on_the_same_listener(self):
        async with AsyncExitStack() as stack:
            websocket = await stack.enter_async_context(connect(self.url.replace("http://", "ws://") + "/ws"))
            stream = await stack.enter_async_context(self.client.stream("GET", "/events"))
            lines = stream.aiter_lines()
            self.assertEqual((await self.sse_snapshot(lines, "one"))["captured"], "one")
            self.write_app("two")
            await self.until(lambda: "Starting a new generation" in self.logs())
            self.assertEqual((await self.client.get("/")).status_code, 503)
            with self.assertRaises(InvalidStatus) as rejected:
                async with connect(self.url.replace("http://", "ws://") + "/ws"):
                    self.fail("WebSocket entered during serial handoff")
            self.assertEqual(rejected.exception.response.status_code, 403)
            self.assertEqual((await self.ws_snapshot(websocket))["captured"], "one")
            self.assertEqual((await self.sse_snapshot(lines, "two"))["captured"], "one")
            self.assertNotIn(["start", "two"], self.records())
            await websocket.close()
            await self.until(lambda: ["ws_exit", "one"] in self.records())
            self.assertNotIn(["stop", "one"], self.records())
            self.assertNotIn(["start", "two"], self.records())
            await stream.aclose()
            second = await self.response("two")
            self.assertEqual((second["pid"], second["port"], second["shared_id"]), (self.original["pid"], self.original["port"], self.original["shared_id"]))
            async with connect(self.url.replace("http://", "ws://") + "/ws") as fresh:
                self.assertEqual((await self.ws_snapshot(fresh))["captured"], "two")

        self.write_app("three")
        third = await self.response("three")
        self.assertEqual((third["pid"], third["port"]), (self.original["pid"], self.original["port"]))
        records = self.records()
        self.assertLess(records.index(["stop", "one"]), records.index(["start", "two"]))
        self.assertLess(records.index(["stop", "two"]), records.index(["start", "three"]))
        self.assertEqual(records.count(["shared_start", "shared"]), 1)
        self.assertEqual(self.logs().count("Started server process"), 1)
        self.assertEqual(self.logs().count("Uvicorn running on"), 1)
        self.assertNotIn("FileExistsError", self.logs())

    async def test_failed_startup_returns_503_until_a_later_source_edit_recovers(self):
        self.write_app("bad")
        await self.until(lambda: ["stop", "bad"] in self.records())
        self.assertEqual((await self.client.get("/")).status_code, 503)
        self.assertEqual(self.records().count(["start", "one"]), 1)
        self.write_app("recovered")
        recovered = await self.response("recovered")
        self.assertEqual((recovered["pid"], recovered["port"], recovered["shared_id"]), (self.original["pid"], self.original["port"], self.original["shared_id"]))
        records = self.records()
        self.assertLess(records.index(["stop", "one"]), records.index(["start", "bad"]))
        self.assertLess(records.index(["stop", "bad"]), records.index(["start", "recovered"]))
        self.assertEqual(records.count(["shared_start", "shared"]), 1)
        self.assertNotIn("FileExistsError", self.logs())
        self.assertEqual(self.logs().count("Started server process"), 1)

    @unittest.skipIf(sys.platform == "win32", "Windows terminate does not request graceful ASGI shutdown")
    async def test_shutdown_during_serial_gap_does_not_start_the_candidate(self):
        async with connect(self.url.replace("http://", "ws://") + "/ws"):
            self.write_app("two")
            await self.until(lambda: "Starting a new generation" in self.logs())
            self.assertEqual((await self.client.get("/")).status_code, 503)
            self.process.terminate()
            await asyncio.wait_for(self.process.wait(), 8)
        records = self.records()
        self.assertNotIn(["start", "two"], records)
        self.assertLess(records.index(["stop", "one"]), records.index(["shared_stop", "shared"]))
        self.assertIn("Application shutdown complete", self.logs())


class WatcherGenerationTests(GenerationCLITestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_server()

    async def test_real_reload_preserves_streams_and_exposes_binding_boundaries(self):
        async with AsyncExitStack() as stack:
            ws = await stack.enter_async_context(connect(self.url.replace("http://", "ws://") + "/ws"))
            sse = await stack.enter_async_context(self.client.stream("GET", "/events"))
            lines = sse.aiter_lines()
            self.assertEqual((await self.sse_snapshot(lines, "one"))["captured"], "one")
            old = await self.ws_snapshot(ws)
            self.assertTrue(old["same_class"])
            for version in ("two", "three"):
                self.write_app(version)
                new = await self.response(version)
                self.assertEqual(new["pid"], old["pid"])
                self.assertEqual(new["shared_id"], old["shared_id"])
                snapshot = await self.ws_snapshot(ws)
                self.assertEqual((snapshot["captured"], snapshot["global"], snapshot["patch"]), ("one", version, version))
                self.assertFalse(snapshot["same_class"])
                self.assertGreater(snapshot["installs"], old["installs"])
                self.assertEqual((await self.sse_snapshot(lines, version))["captured"], "one")
                async with connect(self.url.replace("http://", "ws://") + "/ws") as fresh:
                    self.assertEqual((await self.ws_snapshot(fresh))["captured"], version)
            self.assertIn(["module_dispose", "one"], self.records())
            self.assertNotIn(["stop", "one"], self.records())

            self.write_app("bad")
            await self.until(lambda: ["stop", "bad"] in self.records())
            rolled_back = await self.response("three")
            self.assertEqual((rolled_back["captured"], rolled_back["global"], rolled_back["patch"]), ("three", "bad", "bad"))
            self.assertEqual((await self.ws_snapshot(ws))["captured"], "one")

            self.write_app("four")
            await self.response("four")
            self.write_source("helper.py", 'def value(captured="h2"): return captured\n')
            await self.until(lambda: self.logs().count("Starting a new generation") >= 5)
            async with asyncio.timeout(10):
                while (await self.response("four"))["helper_captured"] != "h2":  # noqa: ASYNC110 - polling a separate process
                    await asyncio.sleep(0.03)
            snapshot = await self.ws_snapshot(ws)
            self.assertEqual((snapshot["helper_captured"], snapshot["helper_live"]), ("h1", "h2"))
            self.assertEqual((await self.sse_snapshot(lines, "four"))["captured"], "one")

        await self.until(lambda: ["stop", "one"] in self.records())
        records = self.records()
        self.assertLess(records.index(["ws_exit", "one"]), records.index(["stop", "one"]))
        self.assertLess(records.index(["sse_exit", "one"]), records.index(["stop", "one"]))
        self.assertEqual(records.count(["shared_start", "shared"]), 1)
        self.assertEqual(self.logs().count("Started server process"), 1)
        self.assertEqual(self.logs().count("Uvicorn running on"), 1)
        await self.stop()
        if sys.platform != "win32":
            self.assertEqual(self.records()[-1], ["shared_stop", "shared"])
        for unexpected in ("Task was destroyed", "cancel scope", "AssertionError"):
            self.assertNotIn(unexpected, self.logs())

    async def test_changes_during_candidate_startup_are_replayed(self):
        self.write_app("slow")
        await self.until(lambda: ["start", "slow"] in self.records())
        self.assertEqual((await self.response("one"))["global"], "slow")
        self.write_app("last")
        await asyncio.sleep(0.4)
        self.assertNotIn(["start", "last"], self.records())
        (self.root / "release-slow").touch()
        result = await self.response("last")
        self.assertEqual(result["pid"], self.original["pid"])
        self.assertEqual(self.logs().count("Started server process"), 1)
        self.assertEqual(self.records().count(["shared_start", "shared"]), 1)

    @unittest.skipIf(sys.platform == "win32", "Windows terminate does not request graceful ASGI shutdown")
    async def test_shutdown_during_startup_does_not_reopen_the_watcher(self):
        self.write_app("slow")
        await self.until(lambda: ["start", "slow"] in self.records())
        self.process.terminate()
        await self.until(lambda: "Shutting down" in self.logs())
        self.write_app("must_not_start")
        (self.root / "release-slow").touch()
        await asyncio.wait_for(self.process.wait(), 8)
        records = self.records()
        self.assertNotIn(["start", "must_not_start"], records)
        self.assertEqual(records.count(["stop", "one"]), 1)
        self.assertEqual(records.count(["stop", "slow"]), 1)
        self.assertEqual(records[-1], ["shared_stop", "shared"])
        for unexpected in ("AsyncLibraryNotFoundError", "Task was destroyed", "never retrieved"):
            self.assertNotIn(unexpected, self.logs())


class GenerationStartupFailureTests(GenerationCLITestCase):
    async def test_malformed_shared_lifespan_reference_is_a_usage_error(self):
        for reference in (":shared", "main:", "main:shared:extra"):
            with self.subTest(reference=reference):
                await self.start_server(wait_started=False, lifespan_shared=reference)
                self.assertEqual(await asyncio.wait_for(self.process.wait(), 15), 2, self.logs())

    async def test_explicit_shared_lifespan_must_be_callable(self):
        self.write_source("resources.py", "lifespan = None\n")
        await self.start_server(wait_started=False, lifespan_shared="resources:lifespan")
        await self.until(lambda: self.process.returncode is not None or ["start", "one"] in self.records())
        self.assertEqual(self.process.returncode, 2, self.logs())
        self.assertIn("resources:lifespan", self.logs())
        self.assertNotIn(["start", "one"], self.records())

    async def test_failed_initial_startup_keeps_shared_resources_until_cleanup_returns(self):
        self.write_app("fail_cleanup")
        await self.start_server(wait_started=False, shutdown_timeout=0.05)
        await self.until(lambda: ["startup_cleanup_start", "fail_cleanup"] in self.records())
        async with asyncio.timeout(3):
            await self.until(lambda: "Application startup failed" in self.logs())
        await asyncio.sleep(0.15)
        self.assertIsNone(self.process.returncode)
        self.assertNotIn(["shared_stop", "shared"], self.records())
        self.assertNotIn(["stop", "fail_cleanup"], self.records())
        (self.root / "release-cleanup").touch()
        await asyncio.wait_for(self.process.wait(), 8)
        records = self.records()
        self.assertEqual(records.count(["stop", "fail_cleanup"]), 1)
        self.assertEqual(records[-1], ["shared_stop", "shared"])
        self.assertNotIn("AssertionError", self.logs())


@unittest.skipIf(sys.platform == "win32", "Windows terminate does not request graceful ASGI shutdown")
class GenerationShutdownTests(GenerationCLITestCase):
    async def test_shutdown_deadline_rejects_final_sse_body(self):
        await self.start_server(drain_timeout=0)
        async with self.client.stream("GET", "/events/final-on-cancel") as response:
            lines = response.aiter_lines()
            self.assertEqual(await anext(lines), "data: ready")
            self.process.terminate()
            with self.assertRaises(httpx.RemoteProtocolError):
                async for line in lines:
                    self.assertNotEqual(line, "data: final")

        await asyncio.wait_for(self.process.wait(), 8)
        records = self.records()
        self.assertIn(["sse_final_rejected", "one"], records)
        self.assertLess(records.index(["sse_exit", "one"]), records.index(["stop", "one"]))

    async def test_signal_during_startup_rollback_preserves_cleanup_order(self):
        self.write_app("fail_cleanup")
        release = self.root / "release-cleanup"

        async def stop_during_rollback():
            log_start = len(self.logs())
            await self.start_server(wait_started=False, shutdown_timeout=0.05)
            await self.until(lambda: "Application startup failed" in self.logs()[log_start:])
            self.process.terminate()
            release.touch()
            status = await asyncio.wait_for(self.process.wait(), 8)
            release.unlink()
            self.assertEqual(self.records()[-2:], [["stop", "fail_cleanup"], ["shared_stop", "shared"]])
            return status

        status = await stop_during_rollback()
        (self.root / "fail-rollback").touch()
        self.assertEqual(await stop_during_rollback(), status)
        self.assertIn("rollback flush failed", self.logs())

    async def test_signal_during_candidate_acknowledgement_closes_admission(self):
        await self.start_server()
        self.write_app("signal_on_ack")
        await asyncio.wait_for(self.process.wait(), 8)
        self.assertIn("HotReload shut down during candidate startup", self.logs())
        self.assertEqual(self.records().count(["stop", "signal_on_ack"]), 1)
        self.assertEqual(self.records()[-1], ["shared_stop", "shared"])

    async def test_initial_startup_signal_still_orders_lifespan_shutdown(self):
        self.write_app("slow")
        await self.start_server(wait_started=False)
        await self.until(lambda: ["start", "slow"] in self.records())
        self.process.terminate()
        (self.root / "release-slow").touch()
        await asyncio.wait_for(self.process.wait(), 8)
        records = self.records()
        self.assertEqual(records.count(["stop", "slow"]), 1)
        self.assertEqual(records.count(["shared_stop", "shared"]), 1)
        self.assertLess(records.index(["stop", "slow"]), records.index(["shared_stop", "shared"]))
        self.assertIn("Application shutdown complete", self.logs())

    async def test_pending_candidate_cannot_commit_while_shutdown_waits_for_http(self):
        await self.start_server()
        async with self.client.stream("GET", "/hold"):
            await self.until(lambda: ["request_start", "one"] in self.records())
            self.write_app("slow")
            await self.until(lambda: ["start", "slow"] in self.records())
            self.process.terminate()
            await self.until(lambda: "Shutting down" in self.logs())
            (self.root / "release-slow").touch()
            await self.until(lambda: ["stop", "slow"] in self.records())
            # The candidate is already rejected and cleaned while Uvicorn is
            # still waiting for the original HTTP scope to finish.
            self.assertNotIn(["request_exit", "one"], self.records())
            self.assertNotIn(["stop", "one"], self.records())
            self.assertIn("HotReload shut down during candidate startup", self.logs())
            (self.root / "release-handler").touch()
            await asyncio.wait_for(self.process.wait(), 8)
        self.assertEqual(self.records()[-1], ["shared_stop", "shared"])

    async def test_server_timeout_does_not_interrupt_retired_scope_cleanup(self):
        await self.start_server(drain_timeout=1)
        async with self.client.stream("GET", "/cleanup"):
            await self.until(lambda: ["request_start", "one"] in self.records())
            self.write_app("two")
            await self.response("two")
            await self.until(lambda: ["request_cleanup_start", "one"] in self.records())
            self.process.terminate()
            await self.until(lambda: "timeout graceful shutdown exceeded" in self.logs())
            await asyncio.sleep(0.2)
            self.assertNotIn(["request_cleanup_interrupted", "one"], self.records())
            self.assertNotIn(["stop", "one"], self.records())
            (self.root / "release-cleanup").touch()
            await asyncio.wait_for(self.process.wait(), 8)
        records = self.records()
        self.assertLess(records.index(["request_cleanup_done", "one"]), records.index(["stop", "one"]))
        self.assertEqual(records[-1], ["shared_stop", "shared"])


if __name__ == "__main__":
    unittest.main()
