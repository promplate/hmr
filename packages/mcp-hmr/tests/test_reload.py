"""Run against one SDK or FastMCP release at a time, outside the workspace environment."""

import asyncio
import os
import subprocess
import unittest
from contextlib import AsyncExitStack
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import server
from mcp.client.stdio import StdioServerParameters, stdio_client

SDK2 = hasattr(server, "MCPServer")
SDK_SERVER = "from mcp.server import MCPServer as Server" if SDK2 else "from mcp.server.fastmcp import FastMCP as Server"
SERVER = "from fastmcp import FastMCP as Server" if find_spec("fastmcp") else SDK_SERVER


def save(path: Path, arg: str, constructor=SERVER):
    path.write_text(f"""{constructor}

from contextlib import asynccontextmanager
from pathlib import Path

@asynccontextmanager
async def lifespan(server):
    Path("started-{arg}").touch()
    yield {{}}

app = Server("example", lifespan=lifespan)

@app.tool()
def echo({arg}: str) -> str:
    return {arg}

@app.resource("demo://items/{arg}")
def item() -> str:
    return "{arg}"

@app.prompt()
def prompt_{arg}() -> str:
    return "{arg}"
""")


class TestReload(unittest.IsolatedAsyncioTestCase):
    def test_parent_import_error(self):
        with TemporaryDirectory() as root:
            package = Path(root, "pkg")
            package.mkdir()
            (package / "__init__.py").write_text("raise ImportError('broken package')")
            result = subprocess.run(["mcp-hmr", "pkg.main:app"], cwd=root, env=os.environ | {"PYTHON_COLORS": "0"}, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("ImportError: broken package", result.stderr)

    @unittest.skipIf(find_spec("fastmcp"), "FastMCP supports HTTP middleware")
    async def test_sdk_rejects_unsupported_middleware(self):
        from mcp_hmr import run_with_hmr
        from starlette.middleware import Middleware
        from starlette.middleware.trustedhost import TrustedHostMiddleware

        with TemporaryDirectory() as root:
            path = Path(root, "example.py")
            save(path, "before")
            middleware = [Middleware(TrustedHostMiddleware, allowed_hosts=["localhost"])]
            async with asyncio.timeout(10):
                with self.assertRaisesRegex(TypeError, "middleware"):
                    await run_with_hmr(f"{path}:app", transport="http", port=0, middleware=middleware)

    async def test_reload(self):
        await self.check_reload("auto")

    @unittest.skipUnless(SDK2, "SDK 1.x always uses the handshake")
    async def test_legacy_client(self):
        await self.check_reload("legacy")

    @unittest.skipUnless(find_spec("fastmcp"), "Requires standalone FastMCP")
    async def test_sdk_through_proxy(self):
        await self.check_reload("auto", SDK_SERVER)

    async def check_reload(self, mode, constructor=SERVER):
        async with asyncio.timeout(30), AsyncExitStack() as stack:
            root = stack.enter_context(TemporaryDirectory())
            path = Path(root, "example.py")
            save(path, "before", constructor)
            target = "./example.py:app" if mode == "legacy" else "example:app"
            transport = stdio_client(StdioServerParameters(command="mcp-hmr", args=[target], cwd=root, env={"FASTMCP_STRICT_INPUT_VALIDATION": "true"}))
            events = asyncio.Queue()
            subscription = None

            async def on_message(message):
                method = getattr(getattr(message, "root", message), "method", "")
                if method.endswith("/list_changed"):
                    events.put_nowait(method)

            if SDK2:
                from mcp import Client  # type: ignore

                client = await stack.enter_async_context(Client(transport, mode=mode, message_handler=on_message))
                if mode == "auto":
                    subscription = await stack.enter_async_context(client.listen(tools_list_changed=True, resources_list_changed=True, prompts_list_changed=True))
            else:
                from mcp import ClientSession

                read, write = await stack.enter_async_context(transport)
                client = await stack.enter_async_context(ClientSession(read, write, message_handler=on_message))
                capabilities = (await client.initialize()).capabilities
                self.assertTrue(all(item and item.listChanged for item in (capabilities.tools, capabilities.resources, capabilities.prompts)), capabilities)

            self.assertIn("before", (await client.list_tools()).tools[0].model_dump(by_alias=True)["inputSchema"]["properties"])
            save(path, "after", constructor)
            if subscription is not None:
                self.assertEqual({type(await anext(subscription)).__name__ for _ in range(3)}, {"ToolsListChanged", "ResourcesListChanged", "PromptsListChanged"})
            else:
                self.assertEqual({await events.get() for _ in range(3)}, {f"notifications/{kind}/list_changed" for kind in ("tools", "resources", "prompts")})

            # Call before re-listing to catch stale schema validation on an existing tool.
            result = await client.call_tool("echo", {"after": "reloaded"})
            self.assertFalse(result.model_dump(by_alias=True)["isError"], result)
            self.assertIn("reloaded", result.model_dump()["content"][0]["text"])
            # A direct SDK manager swap also reloads the tool but skips the target's lifespan.
            self.assertEqual(await asyncio.to_thread(Path(root, "started-after").exists), find_spec("fastmcp") is not None)
            self.assertIn("after", (await client.list_tools()).tools[0].model_dump(by_alias=True)["inputSchema"]["properties"])
            self.assertEqual([str(r.uri) for r in (await client.list_resources()).resources], ["demo://items/after"])
            self.assertEqual([p.name for p in (await client.list_prompts()).prompts], ["prompt_after"])
