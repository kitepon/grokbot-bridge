"""call_poll long-poll (wait_sec) contract."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from call_bridge import server as call_server  # noqa: E402
from call_bridge.auth import OPEN  # noqa: E402
from call_bridge.db import CallStore  # noqa: E402


class CallPollWaitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = CallStore(Path(self.temp.name) / "calls.sqlite")
        patcher = mock.patch.object(call_server, "store", self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        p2 = mock.patch.object(call_server, "_principal", lambda ctx: OPEN)
        p2.start()
        self.addCleanup(p2.stop)
        self.sid = self.store.open_session("l1", "Cursor", "ラピ")["session_id"]

    def poll(self, wait_sec: int = 0, **kw):
        return asyncio.run(call_server.call_poll(self.sid, "member", 0, wait_sec, None, **kw))

    def test_zero_returns_immediately(self) -> None:
        t = time.monotonic()
        self.assertEqual(self.poll(0)["messages"], [])
        self.assertLess(time.monotonic() - t, 0.5)

    def test_message_present_returns_immediately(self) -> None:
        self.store.send_message(self.sid, "local", "hi")
        t = time.monotonic()
        self.assertEqual(len(self.poll(20)["messages"]), 1)
        self.assertLess(time.monotonic() - t, 0.5)

    def test_timeout_is_empty(self) -> None:
        t = time.monotonic()
        self.assertEqual(self.poll(1)["messages"], [])
        self.assertGreaterEqual(time.monotonic() - t, 0.9)

    def test_wake_on_message(self) -> None:
        async def run():
            task = asyncio.create_task(call_server.call_poll(self.sid, "member", 0, 20, None))
            await asyncio.sleep(0.3)
            await asyncio.to_thread(self.store.send_message, self.sid, "local", "late")
            return await asyncio.wait_for(task, 5)
        out = asyncio.run(run())
        self.assertEqual(len(out["messages"]), 1)
        self.assertTrue(out["messages"][0]["message"].startswith("late"))

    def test_wake_on_hangup(self) -> None:
        async def run():
            task = asyncio.create_task(call_server.call_poll(self.sid, "member", 0, 20, None))
            await asyncio.sleep(0.3)
            await asyncio.to_thread(self.store.hangup, self.sid, "local")
            return await asyncio.wait_for(task, 5)
        out = asyncio.run(run())
        self.assertEqual(out["status"], "hungup")

    def test_error_returns_immediately(self) -> None:
        t = time.monotonic()
        out = asyncio.run(call_server.call_poll("nope", "member", 0, 20, None))
        self.assertEqual(out["error"], "not_found")
        self.assertLess(time.monotonic() - t, 0.5)

    def test_clamp(self) -> None:
        self.assertEqual([call_server._clamp_wait(n) for n in (-5, 0, 7, 25, 999)], [0, 0, 7, 25, 25])


if __name__ == "__main__":
    unittest.main()
