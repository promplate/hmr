import asyncio
import json
from contextlib import asynccontextmanager
from unittest import IsolatedAsyncioTestCase

from fastapi import FastAPI, Request
from fastapi_reloader import patch_for_auto_reloading, reloader_route_middleware
from starlette.types import ASGIApp, Message, Scope
from uvicorn import Config
from uvicorn.lifespan.on import LifespanOn


async def get(app: ASGIApp, state: dict[str, object]):
    """Call the ASGI app directly with a shallow copy of Uvicorn's lifespan state."""
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "state": state.copy(),
    }
    messages: list[Message] = []
    request_received = False
    response_finished = asyncio.Event()

    async def receive() -> Message:
        nonlocal request_received
        if not request_received:
            request_received = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await response_finished.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message):
        messages.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            response_finished.set()

    await asyncio.wait_for(app(scope, receive, send), 5)
    return json.loads(b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body"))


class RefreshLifespanTests(IsolatedAsyncioTestCase):
    async def test_stateless_app_without_lifespan_state_support(self):
        app = patch_for_auto_reloading(FastAPI())
        scope: Scope = {"type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.0"}}
        events = iter(["lifespan.startup", "lifespan.shutdown"])
        replies: list[str] = []

        async def receive() -> Message:
            return {"type": next(events)}

        async def send(message: Message):
            replies.append(message["type"])

        await asyncio.wait_for(app(scope, receive, send), 5)
        self.assertEqual(replies, ["lifespan.startup.complete", "lifespan.shutdown.complete"])

    async def test_request_state_is_a_shallow_copy(self):
        for mode in ("native", "middleware", "refresh"):
            with self.subTest(mode=mode):
                await self.check_mode(mode)

    async def check_mode(self, mode: str):
        resource = {"counter": 0}
        lifecycle: list[str] = []

        @asynccontextmanager
        async def lifespan(_):
            lifecycle.append("startup")
            yield {"pool": resource, "marker": "original"}
            lifecycle.append("shutdown")

        app = FastAPI(lifespan=lifespan)

        @app.get("/")
        async def read_pool(request: Request):
            self.assertIs(request.state.pool, resource)
            marker = request.state.marker
            request.state.marker = "request-local"
            request.state.extra = True
            resource["counter"] += 1
            return {"marker": marker, "counter": resource["counter"]}

        if mode == "middleware":
            app.add_middleware(reloader_route_middleware)
        elif mode == "refresh":
            app = patch_for_auto_reloading(app)

        server = LifespanOn(Config(app, lifespan="on", log_config=None))
        await asyncio.wait_for(server.startup(), 5)
        self.assertFalse(server.should_exit)
        try:
            for count in (1, 2):
                self.assertEqual(await get(app, server.state), {"marker": "original", "counter": count})
                self.assertEqual(server.state["marker"], "original")
                self.assertNotIn("extra", server.state)
                self.assertIs(server.state["pool"], resource)
        finally:
            await asyncio.wait_for(server.shutdown(), 5)
        self.assertEqual(lifecycle, ["startup", "shutdown"])
