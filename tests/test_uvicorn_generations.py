"""Real sockets and source edits: python -m unittest discover -s tests -v."""

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from inspect import isawaitable
from pathlib import Path

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

PACKAGE = Path(__file__).resolve().parents[1] / "packages" / "uvicorn-hmr"
RESOURCES = """
import json
from pathlib import Path

def event(name, version=None):
    with Path("events.jsonl").open("a") as output:
        output.write(json.dumps({"event": name, "version": version}) + "\\n")

async def shared(scope, receive, send):
    assert (await receive())["type"] == "lifespan.startup"
    resource = {"closed": False}
    scope["state"]["shared"] = resource
    event("shared.start")
    try:
        await send({"type": "lifespan.startup.complete"})
        assert (await receive())["type"] == "lifespan.shutdown"
    finally:
        resource["closed"] = True
        event("shared.stop")
    await send({"type": "lifespan.shutdown.complete"})
"""
APP = """
import asyncio
import builtins
import json
import os
from contextlib import suppress
from pathlib import Path
from resources import event

VERSION = "__VERSION__"
MODE = "__MODE__"
builtins.generation_patch = lambda value=VERSION: value

def create(version, mode):
    # Explicit closure binding is intentional: HMR does not snapshot globals.
    def snapshot(scope):
        state = scope["state"]
        shared = state["shared"]
        generation = state.get("generation", {})
        assert not shared["closed"]
        assert not generation.get("closed", False)
        return {
            "version": version, "global": VERSION,
            "patch": builtins.generation_patch(), "pid": os.getpid(),
            "shared": id(shared), "generation": generation.get("version"),
            "peer": scope.get("client"),
        }

    async def app(scope, receive, send):
        kind = scope["type"]
        if kind == "lifespan":
            assert (await receive())["type"] == "lifespan.startup"
            resource = {"version": version, "closed": False}
            scope["state"]["generation"] = resource
            event("start", version)
            try:
                if mode == "block":
                    while not Path("release-" + version).exists():
                        await asyncio.sleep(0.01)
                elif mode == "hang":
                    await asyncio.Event().wait()
                elif mode == "fail":
                    await send({"type": "lifespan.startup.failed", "message": "expected candidate failure"})
                    return
                await send({"type": "lifespan.startup.complete"})
                assert (await receive())["type"] == "lifespan.shutdown"
                event("shutdown", version)
            finally:
                # Keep a local resource reference; module globals may have changed.
                resource["closed"] = True
                event("cleanup", version)
            await send({"type": "lifespan.shutdown.complete"})
            return

        if kind == "websocket":
            event("ws.open", version)
            try:
                assert (await receive())["type"] == "websocket.connect"
                await send({"type": "websocket.accept"})
                while (await receive())["type"] != "websocket.disconnect":
                    await send({"type": "websocket.send", "text": json.dumps(snapshot(scope))})
            finally:
                event("ws.closed", version)
        elif scope["path"] == "/sse":
            event("sse.open", version)
            async def disconnected():
                while (await receive())["type"] != "http.disconnect":
                    pass
            disconnect = asyncio.create_task(disconnected())
            try:
                await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
                while not disconnect.done():
                    body = ("data: " + json.dumps(snapshot(scope)) + "\\n\\n").encode()
                    await send({"type": "http.response.body", "body": body, "more_body": True})
                    await asyncio.wait((disconnect,), timeout=0.03)
            finally:
                disconnect.cancel()
                with suppress(asyncio.CancelledError):
                    await disconnect
                event("sse.closed", version)
        else:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": json.dumps(snapshot(scope)).encode()})
    return app

app = create(VERSION, MODE)
"""


class GenerationSocketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "resources.py").write_text(RESOURCES)
        self.write_app("one")
        self.log = (self.root / "server.log").open("w+")
        self.addCleanup(self.log.close)
        self.process = None
        self.addAsyncCleanup(self.stop)
        self.http = await self.enterAsyncContext(httpx.AsyncClient(timeout=2, trust_env=False))
        # A streaming response occupies its connection; keep the HTTP probe separate.
        self.streams = await self.enterAsyncContext(httpx.AsyncClient(timeout=2, trust_env=False))

    def write_app(self, version, mode="normal"):
        (self.root / "main.py").write_text(APP.replace("__VERSION__", version).replace("__MODE__", mode))

    async def edit(self, version, mode="normal"):
        if os.environ.get("WATCHFILES_FORCE_POLLING"):
            await asyncio.sleep(1.1)  # Some polling backends have coarse timestamps.
        self.write_app(version, mode)

    def logs(self):
        return re.sub(r"\x1b\[[0-9;]*m", "", (self.root / "server.log").read_text())

    def events(self):
        path = self.root / "events.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def count(self, name, version=None):
        return self.events().count({"event": name, "version": version})

    async def wait(self, predicate):
        deadline = asyncio.get_running_loop().time() + 15
        while asyncio.get_running_loop().time() < deadline:
            try:
                result = predicate()
                if isawaitable(result):
                    result = await result
                if result:
                    return result
            except (OSError, ValueError, httpx.RequestError):
                pass
            if self.process is not None and self.process.poll() is not None:
                break
            await asyncio.sleep(0.02)
        self.fail(f"Events: {self.events()}\n{self.logs()}")

    async def start(self, *, startup_timeout: float = 2, drain_timeout: float = 8, generation_lifespan="on"):
        self.process = await asyncio.to_thread(
            subprocess.Popen,
            [
                sys.executable,
                "-m",
                "uvicorn_hmr",
                "main:app",
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--generations",
                "--lifespan-shared",
                "resources:shared",
                "--reload-exclude",
                "resources.py",
                "--generation-lifespan",
                generation_lifespan,
                "--startup-timeout",
                str(startup_timeout),
                "--shutdown-timeout",
                "2",
                "--drain-timeout",
                str(drain_timeout),
            ],
            cwd=self.root,
            env={**os.environ, "PYTHONPATH": str(PACKAGE), "NO_HMR_DAEMON": "1", "PYTHONUNBUFFERED": "1"},
            stdout=self.log,
            stderr=self.log,
        )
        self.address = await self.wait(lambda: (match := re.search(r"Uvicorn running on (http://\S+)", self.logs())) and match.group(1))
        return await self.response("one")

    async def stop(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            if sys.platform == "win32":
                await asyncio.to_thread(subprocess.run, ["taskkill", "/PID", str(self.process.pid), "/T", "/F"], check=False, capture_output=True)
            else:
                self.process.terminate()
            try:
                await asyncio.to_thread(self.process.wait, 8)
            except subprocess.TimeoutExpired:
                self.process.kill()
                await asyncio.to_thread(self.process.wait)
                self.fail(f"Server did not terminate\n{self.logs()}")
        text = self.logs()
        self.assertNotIn("AssertionError", text)
        self.assertNotIn("Task was destroyed", text)
        self.assertNotIn("Task exception was never retrieved", text)
        self.assertNotIn("cancel scope", text)

    async def response(self, version):
        async def check():
            response = await self.http.get(self.address)
            response.raise_for_status()
            value = response.json()
            return value if value["version"] == version else None

        return await self.wait(check)

    async def websocket(self):
        return await self.enterAsyncContext(connect(self.address.replace("http:", "ws:"), ping_interval=None, open_timeout=5, close_timeout=2))

    async def echo(self, websocket):
        await websocket.send("probe")
        return json.loads(await asyncio.wait_for(websocket.recv(), 2))

    async def stream(self):
        response = await self.enterAsyncContext(self.streams.stream("GET", self.address + "/sse"))
        response.raise_for_status()
        return response, response.aiter_lines()

    async def next_event(self, lines, *, version, global_version):
        async with asyncio.timeout(5):
            async for line in lines:
                if line.startswith("data: "):
                    value = json.loads(line[6:])
                    if value["version"] == version and value["global"] == global_version:
                        return value
        self.fail("SSE ended before the expected event")

    async def test_refresh_and_its_alias_are_rejected_before_startup(self):
        for option in ("--refresh", "--reload"):
            with self.subTest(option=option):
                result = await asyncio.to_thread(
                    subprocess.run,
                    [sys.executable, "-m", "uvicorn_hmr", "main:app", "--generations", option],
                    cwd=self.root,
                    env={**os.environ, "PYTHONPATH": str(PACKAGE), "NO_HMR_DAEMON": "1", "NO_COLOR": "1"},
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("lifespan state", result.stderr)
                self.assertEqual(self.events(), [])

    async def test_connections_pin_generations_and_drain_independently(self):
        first = await self.start()
        oldest_ws = await self.websocket()
        stream, lines = await self.stream()
        self.assertEqual((await self.echo(oldest_ws))["generation"], "one")
        await self.next_event(lines, version="one", global_version="one")

        await self.edit("two")
        second = await self.response("two")
        middle_ws = await self.websocket()
        self.assertEqual((await self.echo(middle_ws))["generation"], "two")
        await self.edit("three")
        third = await self.response("three")
        newest_ws = await self.websocket()
        self.assertEqual((await self.echo(newest_ws))["generation"], "three")

        old = await self.echo(oldest_ws)
        self.assertEqual((old["version"], old["generation"], old["global"], old["patch"]), ("one", "one", "three", "three"))
        streamed = await self.next_event(lines, version="one", global_version="three")
        self.assertEqual(streamed["generation"], "one")
        self.assertEqual((await self.echo(middle_ws))["version"], "two")
        for value in (second, third, old, streamed):
            self.assertEqual((value["pid"], value["shared"]), (first["pid"], first["shared"]))
        self.assertEqual(first["peer"], second["peer"])
        self.assertEqual(first["peer"], third["peer"])
        self.assertEqual(self.logs().count("Uvicorn running on"), 1)
        self.assertEqual(self.count("shared.start"), 1)
        self.assertEqual([self.count("start", version) for version in ("one", "two", "three")], [1, 1, 1])
        self.assertEqual(self.count("shutdown", "one"), 0)
        self.assertEqual(self.count("shutdown", "two"), 0)

        await middle_ws.close()
        await self.wait(lambda: self.count("shutdown", "two") == 1)
        self.assertEqual(self.count("shutdown", "one"), 0)
        await oldest_ws.close()
        await self.wait(lambda: self.count("ws.closed", "one") == 1)
        self.assertEqual(self.count("shutdown", "one"), 0)  # The SSE scope still owns this generation.
        await stream.aclose()
        await self.wait(lambda: self.count("shutdown", "one") == 1)
        await newest_ws.close()
        self.assertEqual(self.count("shutdown", "three"), 0)
        await self.http.aclose()
        await self.stop()
        if sys.platform != "win32":
            self.assertEqual(self.count("shutdown", "three"), 1)
            self.assertEqual(self.count("shared.stop"), 1)
            self.assertEqual(self.events()[-1]["event"], "shared.stop")

    async def test_startup_rollback_timeout_and_changes_during_startup(self):
        first = await self.start(startup_timeout=2.5)
        websocket = await self.websocket()
        stream, lines = await self.stream()
        await self.next_event(lines, version="one", global_version="one")
        await self.edit("two", "block")
        await self.wait(lambda: self.count("start", "two") == 1)
        self.assertEqual((await self.response("one"))["pid"], first["pid"])
        self.assertEqual((await self.echo(websocket))["version"], "one")
        await self.next_event(lines, version="one", global_version="two")
        await self.edit("three")
        await asyncio.sleep(0.25)  # Let the watcher observe the edit while startup is blocked.
        self.assertEqual(self.count("start", "three"), 0)
        await self.response("one")
        (self.root / "release-two").touch()
        await self.response("three")
        await self.wait(lambda: self.count("shutdown", "two") == 1)

        for version, mode in (("failed", "fail"), ("timed-out", "hang")):
            await self.edit(version, mode)
            await self.wait(lambda version=version: self.count("cleanup", version) == 1)
            current = await self.response("three")
            self.assertEqual(current["generation"], "three")
            self.assertEqual(current["global"], version)  # Routing rollback cannot undo module execution.
            self.assertEqual(self.count("shutdown", version), 0)
            old = await self.echo(websocket)
            self.assertEqual((old["version"], old["generation"], old["global"], old["patch"]), ("one", "one", version, version))
            streamed = await self.next_event(lines, version="one", global_version=version)
            self.assertEqual(streamed["generation"], "one")

        await self.edit("recovered")
        recovered = await self.response("recovered")
        self.assertEqual((recovered["pid"], recovered["shared"]), (first["pid"], first["shared"]))
        newest = await self.websocket()
        self.assertEqual((await self.echo(newest))["generation"], "recovered")
        self.assertEqual((await self.echo(websocket))["version"], "one")
        await self.next_event(lines, version="one", global_version="recovered")
        self.assertEqual(self.logs().count("Uvicorn running on"), 1)
        self.assertEqual(self.count("shared.start"), 1)
        await websocket.close()
        await stream.aclose()
        await self.wait(lambda: self.count("shutdown", "one") == 1)

    async def test_drain_deadline_closes_websocket_with_1012(self):
        await self.start(drain_timeout=0.3)
        websocket = await self.websocket()
        stream, lines = await self.stream()
        await self.next_event(lines, version="one", global_version="one")
        await self.edit("two")
        await self.response("two")
        with self.assertRaises(ConnectionClosed) as closed:
            await asyncio.wait_for(websocket.recv(), 5)
        received = closed.exception.rcvd
        assert received is not None
        self.assertEqual(received.code, 1012)
        await self.wait(lambda: self.count("shutdown", "one") == 1)
        self.assertEqual(self.count("ws.closed", "one"), 1)
        self.assertEqual(self.count("sse.closed", "one"), 1)
        try:
            async with asyncio.timeout(3):
                async for _ in lines:
                    pass
        except (httpx.RemoteProtocolError, httpx.ReadError):
            pass  # Forced drain may truncate an HTTP body that has already started.
        await stream.aclose()
        newest = await self.websocket()
        self.assertEqual((await self.echo(newest))["version"], "two")

    async def test_shared_lifespan_without_generation_lifespans(self):
        first = await self.start(generation_lifespan="off")
        websocket = await self.websocket()
        self.assertIsNone(first["generation"])
        await self.edit("two")
        second = await self.response("two")
        old = await self.echo(websocket)
        self.assertEqual((old["version"], old["global"]), ("one", "two"))
        self.assertEqual(first["shared"], second["shared"])
        self.assertEqual(self.count("shared.start"), 1)
        self.assertEqual(self.count("start", "one") + self.count("start", "two"), 0)
        await websocket.close()
        await self.http.aclose()
        await self.stop()
        if sys.platform != "win32":
            self.assertEqual(self.count("shared.stop"), 1)


if __name__ == "__main__":
    unittest.main()
