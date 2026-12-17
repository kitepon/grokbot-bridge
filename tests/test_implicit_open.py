"""Tests for B5: implicit call_open in call_send when session_id is omitted."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from call_bridge import server  # noqa: E402
from call_bridge.auth import OPEN, Principal  # noqa: E402
from call_bridge.db import CallStore  # noqa: E402


class ImplicitOpenCallSendTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = CallStore(Path(self._tmp.name) / "calls.db")
        self._orig_store = server.store
        server.store = self.store

    def tearDown(self) -> None:
        server.store = self._orig_store
        self._tmp.cleanup()

    def _session_count(self) -> int:
        return len(self.store.list_sessions())

    def test_bound_bellteam_caller_opens_and_sends_grokbot_in_one_call(self) -> None:
        principal = Principal(name="bellteam-bot", system="bellteam", id="bot-liter")
        with (
            mock.patch.object(server, "resolve_member_agent_id", return_value={"ok": True, "id": "rapi-agent", "name": "ラピ"}),
            mock.patch("call_bridge.directory.member_display_name", return_value="リター"),
            mock.patch("call_bridge.deliver.grokbot_delivery_mode", return_value="courier"),
        ):
            res = server._send(
                principal,
                None,
                "local",
                "最初のメッセージ",
                True,
                member_name="ラピ",
                purpose="確認",
            )

        self.assertNotIn("error", res)
        self.assertEqual(res["seq"], 1)
        self.assertEqual(res["from_party"], "local")
        self.assertEqual(res["status"], "open")
        self.assertEqual(res["member_name"], "ラピ")
        self.assertEqual(res["member_id"], "rapi-agent")
        self.assertEqual(res["member_system"], "grokbot")
        self.assertEqual(res["delivery"]["status"], "queued")

        sid = res["session_id"]
        sess = self.store.get_session(sid)
        self.assertIsNotNone(sess)
        self.assertEqual(sess["local_system"], "bellteam")
        self.assertEqual(sess["local_id"], "bot-liter")
        self.assertEqual(sess["local_label"], "リター")
        self.assertEqual(sess["member_system"], "grokbot")
        self.assertEqual(sess["member_id"], "rapi-agent")
        self.assertEqual(sess["member_name"], "ラピ")
        self.assertEqual(sess["purpose"], "確認")

        # Outbox row and receipt path work identically to explicit call_open + call_send
        outbox = self.store.grokbot_outbox_row(sid, 1)
        self.assertIsNotNone(outbox)
        self.assertEqual(outbox["state"], "queued")

        hist = self.store.history(sid)
        self.assertEqual(len(hist["messages"]), 1)
        self.assertIn("BellTeamチームのリターからのメッセージです。", hist["messages"][0]["message"])
        self.assertIn("最初のメッセージ", hist["messages"][0]["message"])

        # Follow-up send reuses the same session_id
        with (
            mock.patch("call_bridge.directory.member_display_name", return_value="リター"),
            mock.patch("call_bridge.deliver.grokbot_delivery_mode", return_value="courier"),
        ):
            res2 = server._send(principal, sid, "local", "2通目", False)
        self.assertEqual(res2["session_id"], sid)
        self.assertEqual(res2["seq"], 2)
        self.assertEqual(self._session_count(), 1)

    def test_bound_local_token_without_id_defaults_local_id_to_token_name(self) -> None:
        principal = Principal(name="gemini-chat", system="local", id=None)
        with (
            mock.patch.object(server, "resolve_member_agent_id", return_value={"ok": True, "id": "rapi-agent", "name": "ラピ"}),
            mock.patch("call_bridge.deliver.grokbot_delivery_mode", return_value="courier"),
        ):
            res = server._send(
                principal,
                None,
                "local",
                "やあ",
                True,
                member_name="ラピ",
            )
        self.assertNotIn("error", res)
        sess = self.store.get_session(res["session_id"])
        self.assertEqual(sess["local_system"], "local")
        self.assertEqual(sess["local_id"], "gemini-chat")
        self.assertEqual(sess["local_label"], "gemini-chat")

    def test_bellteam_target_implicit_open_delivers_and_stores(self) -> None:
        principal = Principal(name="gemini-chat", system="local", id="gemini-1")
        with (
            mock.patch.object(server, "resolve_bellteam_member", return_value={"ok": True, "id": "bot-trony", "name": "トロニー"}),
            mock.patch("call_bridge.deliver.send_delivery") as send_delivery,
        ):
            res = server._send(
                principal,
                None,
                "local",
                "完了したよ",
                False,
                member_name="トロニー",
                member_system="bellteam",
            )
        self.assertNotIn("error", res)
        self.assertEqual(res["member_system"], "bellteam")
        self.assertEqual(res["member_id"], "bot-trony")
        self.assertEqual(res["delivery"]["status"], "delivered")
        send_delivery.assert_called_once()
        self.assertEqual(self._session_count(), 1)

    def test_unrestricted_caller_needs_local_id_and_sender_and_creates_no_orphan_on_error(self) -> None:
        # Missing local_id
        res = server._send(OPEN, None, "local", "hello", True, member_name="ラピ", sender_name="Cursor", sender_team="ローカル")
        self.assertEqual(res["error"], "rejected")
        self.assertEqual(self._session_count(), 0)

        # Missing sender_name/sender_team
        res2 = server._send(OPEN, None, "local", "hello", True, member_name="ラピ", local_id="local-1")
        self.assertEqual(res2["error"], "rejected")
        self.assertEqual(self._session_count(), 0)

        # Valid unrestricted implicit open
        with (
            mock.patch.object(server, "resolve_member_agent_id", return_value={"ok": True, "id": "rapi-agent", "name": "ラピ"}),
            mock.patch("call_bridge.deliver.grokbot_delivery_mode", return_value="courier"),
        ):
            res3 = server._send(
                OPEN,
                None,
                "local",
                "hello",
                True,
                sender_name="Cursor",
                sender_team="ローカル",
                member_name="ラピ",
                local_id="local-1",
            )
        self.assertNotIn("error", res3)
        self.assertEqual(self._session_count(), 1)

    def test_safety_checks_leave_zero_orphan_sessions(self) -> None:
        principal = Principal(name="bellteam-bot", system="bellteam", id="bot-liter")

        # from_party="member" without session_id
        res = server._send(principal, None, "member", "reply", False, member_name="ラピ")
        self.assertEqual(res["error"], "rejected")
        self.assertEqual(self._session_count(), 0)

        # blank message
        res = server._send(principal, None, "local", "   ", True, member_name="ラピ")
        self.assertEqual(res["error"], "rejected")
        self.assertEqual(self._session_count(), 0)

        # missing member_name
        res = server._send(principal, None, "local", "hi", True)
        self.assertEqual(res["error"], "rejected")
        self.assertEqual(self._session_count(), 0)

        # spoofed sender_name on bound token -> forbidden, no session row
        with mock.patch("call_bridge.directory.member_display_name", return_value="リター"):
            res = server._send(principal, None, "local", "hi", True, sender_name="別人", member_name="ラピ")
        self.assertEqual(res["error"], "forbidden")
        self.assertEqual(self._session_count(), 0)

        # spoofed local_id on bound token -> forbidden, no session row
        with mock.patch("call_bridge.directory.member_display_name", return_value="リター"):
            res = server._send(principal, None, "local", "hi", True, member_name="ラピ", local_id="bot-other")
        self.assertEqual(res["error"], "forbidden")
        self.assertEqual(self._session_count(), 0)

        # unknown member -> target_not_found, session_created=False, no session row
        with (
            mock.patch("call_bridge.directory.member_display_name", return_value="リター"),
            mock.patch.object(server, "resolve_member_agent_id", return_value={"ok": False, "error": "target_not_found", "detail": "not found"}),
        ):
            res = server._send(principal, None, "local", "hi", True, member_name="存在しない")
        self.assertEqual(res["error"], "target_not_found")
        self.assertFalse(res.get("session_created"))
        self.assertEqual(self._session_count(), 0)

    def test_mcp_schema_and_instructions_reflect_b5(self) -> None:
        tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        send_schema = tools["call_send"].inputSchema
        required = set(send_schema.get("required") or [])
        self.assertNotIn("session_id", required)
        props = set((send_schema.get("properties") or {}).keys())
        for field in ("session_id", "from_party", "message", "member_name", "member_system", "local_id", "local_label", "local_system", "purpose"):
            self.assertIn(field, props)

        self.assertIn("call_directory(query=", server._INSTRUCTIONS)
        self.assertIn("session_id を省", server._INSTRUCTIONS)
        self.assertIn("query", tools["call_directory"].description)
        self.assertIn("member_name", tools["call_send"].description)


if __name__ == "__main__":
    unittest.main()
