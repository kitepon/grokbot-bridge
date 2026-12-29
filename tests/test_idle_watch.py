"""使われない通話を取りに行く間隔（docs/architecture/idle-watch.md）を確認する。"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from call_bridge import local

DAY = 86400.0


class IdleWatchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.sid = str(uuid.uuid4())
        self.now = time.time()
        self.polls: list[float] = []
        self.on_sleep = lambda: None
        self.answer = lambda count: ("hungup" if count >= 3 else "open", [])

        async def sleep(seconds):
            self.now += seconds
            self.on_sleep()
        clock = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now)
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.get = self.get
        client.post.return_value = httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", "http://x"))
        self.client = client
        for patcher in (patch.dict(os.environ, CALL_BRIDGE_STATE=self.temp.name, CALL_BRIDGE_TOKEN="test"),
                        patch.object(local, "time", clock), patch.object(local.asyncio, "sleep", sleep),
                        patch.object(local.httpx, "AsyncClient", return_value=client)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.store = local.LocalStore(self.root)

    async def get(self, url, params=None, headers=None):
        self.polls.append(self.now)
        status, messages = self.answer(len(self.polls))
        return httpx.Response(200, request=httpx.Request("GET", url), json={
            "ok": True, "session_id": self.sid, "party": "local", "status": status, "messages": messages,
            "latest_seq": messages[-1]["seq"] if messages else params["after_seq"]})

    def add(self, age=0.0, **more):
        self.store.add(self.sid, str(uuid.uuid4()), self.root, "ラピ", **more)
        self.set_used(self.now - age)

    def set_used(self, value):
        with self.store.connect() as db:
            db.execute("UPDATE subscriptions SET used_at = ?", (value,))

    def used_at(self):
        return self.store.subscription(self.sid)["used_at"]

    def gaps(self):
        return [after - before for before, after in zip(self.polls, self.polls[1:])]

    async def test_a_call_unused_for_a_day_is_polled_every_five_minutes(self):
        self.add(age=DAY + 1)
        await local.Watchers(self.store).watch(self.sid)
        self.assertEqual(len(self.gaps()), 2)
        for gap in self.gaps():
            self.assertTrue(300 <= gap <= 451, gap)

    async def test_a_call_used_within_a_day_keeps_the_normal_interval(self):
        self.add(age=DAY - 60)
        await local.Watchers(self.store).watch(self.sid)
        self.assertTrue(all(2 <= gap <= 3 for gap in self.gaps()), self.gaps())

    async def test_a_failing_dormant_call_stays_dormant(self):
        self.add(age=DAY + 1)
        real, failed = self.get, []

        async def get(url, params=None, headers=None):
            if not failed:
                failed.append(self.now)
                raise httpx.ConnectError("down")
            return await real(url, params, headers)
        self.client.get = get
        await local.Watchers(self.store).watch(self.sid)
        self.assertGreaterEqual(self.polls[0] - failed[0], 300)

    async def test_sending_wakes_a_dormant_call_within_one_slice(self):
        self.add(age=DAY + 1)
        sent = []

        def send():
            if not sent:
                sent.append(self.now)
                self.store.used(self.sid)
        self.on_sleep = send
        await local.Watchers(self.store).watch(self.sid)
        self.assertLessEqual(self.polls[1] - self.polls[0], 5.1)
        self.assertTrue(2 <= self.gaps()[1] <= 3, self.gaps())

    async def test_a_dormant_call_lets_go_when_asked_to_yield(self):
        self.add(age=DAY + 1)
        asked = []
        self.on_sleep = lambda: asked or asked.append((self.store.ask_to_yield(self.sid), self.now))
        await local.Watchers(self.store).watch(self.sid)
        self.assertTrue(asked[0][0])
        self.assertEqual(len(self.polls), 1)
        self.assertEqual(self.now, asked[0][1])

    async def test_the_first_reply_on_a_dormant_call_brings_it_back(self):
        self.add(age=DAY + 1)
        self.answer = lambda count: ("hungup" if count >= 3 else "open",
                                     [{"seq": 1, "message": "返信", "from_party": "member"}] if count == 1 else [])
        found = local.talk.Conversation("thread", True, "vscode", None, "completed")
        with patch.object(local, "submit_reply", AsyncMock(return_value="queue-id")), \
             patch.object(local, "codex_conversation", AsyncMock(return_value=found)), \
             patch.object(local, "codex_queued", AsyncMock(return_value=(False, found))), \
             patch.object(local, "_CONFIRM_AFTER_SECONDS", 0.0):
            await local.Watchers(self.store).watch(self.sid)
        self.assertTrue(2 <= self.gaps()[0] <= 3, self.gaps())

    def test_only_the_first_sight_of_a_reply_counts_as_use(self):
        self.add(age=2 * DAY)
        self.assertEqual(self.store.reserve(self.sid, 1)[1], "new")
        self.assertEqual(self.used_at(), self.now)
        self.store.hold(self.sid, 1, 1, "launch failed")
        self.set_used(self.now - 2 * DAY)
        self.assertEqual(self.store.reserve(self.sid, 1)[1], "new")  # 保留した返信の試し直し
        self.assertEqual(self.used_at(), self.now - 2 * DAY)

    async def test_a_call_opened_by_an_older_package_is_in_use_and_gets_a_time(self):
        with self.store.connect() as db:
            db.execute("INSERT INTO subscriptions(session_id, thread_id, codex_home, member_name, delivery_mode, "
                       "member_system, harness, cwd) VALUES(?,?,?,?,?,?,?,?)",
                       (self.sid, "t", str(self.root), "ラピ", "queue", None, "codex", None))
        self.assertIsNone(self.used_at())
        await local.Watchers(self.store).watch(self.sid)
        self.assertIsNotNone(self.used_at())
        self.assertTrue(all(2 <= gap <= 3 for gap in self.gaps()), self.gaps())

    def test_migration_uses_the_newest_delivery_else_now(self):
        self.add()
        other = str(uuid.uuid4())
        self.store.add(other, "t", self.root, "ラピ")
        self.store.reserve(self.sid, 1)
        with self.store.connect() as db:
            db.execute("UPDATE deliveries SET at = 1000.0")
            db.execute("ALTER TABLE subscriptions DROP COLUMN used_at")
        self.store = local.LocalStore(self.root)
        self.assertEqual(self.used_at(), 1000.0)
        self.assertEqual(self.store.subscription(other)["used_at"], self.now)
        self.set_used(5.0)
        local.LocalStore(self.root)  # 2回目は触らない
        self.assertEqual(self.used_at(), 5.0)

    async def test_unknown_channel_polls_are_spaced_without_holding_the_call(self):
        self.add(delivery_mode="channel", harness="claude-code")
        self.store.reserve(self.sid, 1)
        self.store.stop(self.sid, "unknown", "timeout", 1)
        self.answer = lambda count: ("open", [])
        watchers = local.Watchers(self.store, receiver=True)
        start, emitted = self.now, AsyncMock(return_value=None)
        with patch.object(local.claude_channel, "emitted_channel", emitted):
            for _ in range(400):  # 受け取り係の見回り（5秒ごと）
                before = self.now
                await watchers.watch(self.sid)
                self.assertEqual(self.now, before)
                self.now += 5
        gaps = [round(gap) for gap in self.gaps()]
        self.assertEqual(gaps[:6], [5, 10, 20, 40, 80, 160])
        self.assertTrue(all(gap == 300 for gap in gaps[6:]), gaps)
        self.assertEqual(emitted.await_count, 400)
        self.assertEqual(self.polls[0], start)
        self.store.adopt_channel(self.sid, "next", None)
        self.answer = lambda count: ("hungup", [])
        with patch.object(local.claude_channel, "close", AsyncMock()):
            await watchers.watch(self.sid)
        self.assertEqual(watchers.recover_at, {})

    async def test_a_send_marks_the_call_and_survives_a_locked_ledger(self):
        self.add(age=2 * DAY)
        remote = AsyncMock(return_value={"seq": 1})
        with patch.object(local, "store", self.store, create=True), patch.object(local, "_remote_tool", remote):
            await local.call_send(self.sid, "member", "x")
            self.assertEqual(self.used_at(), self.now - 2 * DAY)
            await local.call_send(self.sid, "local", "x")
            self.assertEqual(self.used_at(), self.now)
            with patch.object(self.store, "used", side_effect=sqlite3.OperationalError("locked")):
                self.assertEqual(await local.call_send(self.sid, "local", "x"), {"seq": 1})


if __name__ == "__main__":
    unittest.main()
