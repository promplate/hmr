import asyncio
import unittest
from collections.abc import AsyncGenerator
from contextlib import aclosing

from fastapi_reloader import send_reload_signal
from fastapi_reloader.core import requests, subscribe


class RefreshSubscriptionTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_and_reload_remove_only_finished_subscriptions(self):
        initial = len(requests)
        first = (await subscribe()).body_iterator
        second = (await subscribe()).body_iterator
        assert isinstance(first, AsyncGenerator) and isinstance(second, AsyncGenerator)

        async with aclosing(first), aclosing(second), asyncio.timeout(5):
            self.assertEqual(await anext(first), "0\n")
            self.assertEqual(await anext(second), "0\n")
            self.assertEqual(len(requests), initial + 2)

            await first.aclose()
            self.assertEqual(len(requests), initial + 1)
            send_reload_signal()
            messages = [message async for message in second]
            self.assertEqual(messages[-1], "1\n")
            self.assertEqual(len(requests), initial)
