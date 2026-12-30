"""常駐の受け取り係の登録の中身と、Claude Code・Cursor・Grok への登録。端末へは何も登録しない。"""

from __future__ import annotations

import asyncio
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from call_bridge import codex_delivery, conversation, harness_setup, local, receiver
from call_bridge.codex_delivery import DeliveryError, hidden_child


class ReceiverPlanTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {"CALL_BRIDGE_STATE": self.tmp.name, "HOME": self.tmp.name,
                                      "PATH": "/opt/homebrew/bin:/usr/bin", "XDG_CONFIG_HOME": ""})
        env.start()
        self.addCleanup(env.stop)

    def test_macos_agent_runs_in_the_screen_session_and_keeps_the_install_time_path(self) -> None:
        with patch.object(Path, "home", return_value=Path(self.tmp.name)):
            file, body = receiver.launch_agent()
        plan = plistlib.loads(body)
        self.assertEqual(file, Path(self.tmp.name) / "Library/LaunchAgents/dev.kitepon.call-bridge.receiver.plist")
        self.assertEqual(plan["ProgramArguments"], [sys.executable, "-m", "call_bridge.receiver"])
        self.assertEqual((plan["LimitLoadToSessionType"], plan["RunAtLoad"], plan["KeepAlive"]), ("Aqua", True, True))
        self.assertEqual(plan["ProcessType"], "Interactive")  # anything lower is starved on a busy Mac
        self.assertEqual(plan["EnvironmentVariables"]["PATH"], "/opt/homebrew/bin:/usr/bin")
        self.assertEqual(plan["EnvironmentVariables"]["CALL_BRIDGE_STATE"], self.tmp.name)

    def test_linux_unit_quotes_paths_and_starts_with_the_user_session(self) -> None:
        with patch.object(Path, "home", return_value=Path(self.tmp.name)), \
             patch.object(receiver.sys, "executable", "/home/k ite/py%thon"):
            file, body = receiver.systemd_unit()
        self.assertEqual(file, Path(self.tmp.name) / ".config/systemd/user/call-bridge-receiver.service")
        self.assertIn('ExecStart="/home/k ite/py%%thon" "-m" "call_bridge.receiver"', body)
        self.assertIn('Environment="PATH=/opt/homebrew/bin:/usr/bin"', body)
        self.assertIn("WantedBy=default.target", body)

    def test_windows_task_starts_at_logon_in_the_interactive_session_without_a_window(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            python = Path(folder) / "python.exe"
            python.write_text("", encoding="utf-8")
            python.with_name("pythonw.exe").write_text("", encoding="utf-8")
            with patch.object(receiver.sys, "executable", str(python)):
                task = receiver.windows_task("FOX\\kite_ & co")
        self.assertIn("<LogonTrigger>", task)
        self.assertIn("<LogonType>InteractiveToken</LogonType>", task)
        self.assertIn("<UserId>FOX\\kite_ &amp; co</UserId>", task)
        self.assertIn(f"<Command>{python.with_name('pythonw.exe')}</Command>", task)
        self.assertIn("<Arguments>-m call_bridge.receiver</Arguments>", task)

    def test_state_says_running_only_while_a_receiver_holds_the_lock(self) -> None:
        with patch.object(Path, "home", return_value=Path(self.tmp.name)):
            self.assertEqual(receiver.state("linux"), {"registered": False, "running": False})
            held = receiver._claim()
            self.addCleanup(os.close, held)
            self.assertIsNone(receiver._claim())
            self.assertEqual(receiver.state("linux"), {"registered": False, "running": True})
        self.assertFalse(receiver.state("sunos5")["registered"])
        with self.assertRaises(DeliveryError):
            receiver.install("sunos5")

    def test_receiver_starts_watching_calls_opened_after_it_started_but_not_exec_calls(self) -> None:
        store = local.LocalStore(Path(self.tmp.name))
        watched: list[str] = []

        class Recorder:
            def __init__(self, _store, receiver=False):
                self.receiver = receiver

            def start(self, session_id, claimed=None):
                watched.append(session_id)

            async def close(self):
                pass

        first, exec_call, later = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        store.add(first, "thread-a", Path(self.tmp.name), "ナユタ")
        store.add(exec_call, "thread-b", Path(self.tmp.name), "ナユタ", "exec")

        async def scenario() -> None:
            task = asyncio.create_task(receiver.run(scans=2))
            await asyncio.sleep(0)
            store.add(later, "", Path(""), "ナユタ", "manual", harness="grok", cwd=self.tmp.name)
            await task

        with patch.object(local, "Watchers", Recorder), patch.object(receiver, "_SCAN_SECONDS", 0.01):
            asyncio.run(scenario())
        self.assertEqual(set(watched), {first, later})

    def test_receiver_observes_only_unknown_claude_channels_with_reservations(self):
        store = local.LocalStore(Path(self.tmp.name))
        watched = []
        expected = []
        for mode, harness, state, reserved in (
                ("channel", "claude-code", "unknown", True), ("channel", "claude-code", "unknown", False),
                ("channel", "cursor", "unknown", True), ("manual", "claude-code", "unknown", True),
                ("queue", "codex", "unknown", True), ("channel", "claude-code", "paused", True),
                ("channel", "claude-code", "failed", True), ("channel", "claude-code", "closed", True)):
            sid = str(uuid.uuid4())
            store.add(sid, "channel", Path(""), "member", mode, harness=harness)
            if reserved:
                store.reserve(sid, 2)
            store.stop(sid, state, "original cause", 2 if reserved else None)
            if mode == "channel" and harness == "claude-code" and state == "unknown" and reserved:
                expected.append(sid)

        class Recorder:
            def __init__(self, *_args, **_kwargs):
                pass

            def start(self, session_id):
                watched.append(session_id)

            async def close(self):
                pass

        with patch.object(local, "Watchers", Recorder), patch.object(receiver, "_SCAN_SECONDS", 0):
            asyncio.run(receiver.run(scans=1))
        self.assertEqual(watched, expected)
        self.assertEqual(store.active(), [])


class StateAccessTest(unittest.TestCase):
    """置き場は、同じ利用者の普段の権限の process から開けなければならない。"""

    def test_windows_folder_is_made_without_the_owner_only_mode(self) -> None:
        from call_bridge import codex_delivery
        with tempfile.TemporaryDirectory() as tmp:
            modes: list[dict] = []
            real = Path.mkdir

            def mkdir(self, *args, **kwargs):
                if self.name == "state" and kwargs.get("parents"):  # 親をたどった後の、内側の呼び直しは数えない
                    modes.append(kwargs)
                return real(self, *args, **kwargs)

            with patch.object(Path, "mkdir", mkdir):
                codex_delivery.private_dir(Path(tmp) / "win" / "state", windows=True)
                codex_delivery.private_dir(Path(tmp) / "posix" / "state", windows=False)
        self.assertEqual(modes, [{"parents": True, "exist_ok": True}, {"mode": 0o700, "parents": True, "exist_ok": True}])

    def test_setup_grants_the_current_user_the_whole_state_folder_on_windows_only(self) -> None:
        from call_bridge import codex_delivery
        calls: list[list[str]] = []

        def run(command, **_kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "fox\\kite_\n" if command[0] == "whoami" else "", "")

        with tempfile.TemporaryDirectory() as tmp, patch.object(codex_delivery.subprocess, "run", run):
            self.assertIsNone(codex_delivery.grant_user_access(Path(tmp), windows=False))
            self.assertEqual(calls, [])
            self.assertEqual(codex_delivery.grant_user_access(Path(tmp), windows=True), "fox\\kite_")
            self.assertEqual(calls, [["whoami"], ["icacls", tmp, "/grant", "fox\\kite_:(OI)(CI)F", "/T", "/C", "/Q"]])

        def refused(command, **_kwargs):
            return subprocess.CompletedProcess(command, 0 if command[0] == "whoami" else 5,
                                               "fox\\kite_\n" if command[0] == "whoami" else "", "Access is denied.")

        with tempfile.TemporaryDirectory() as tmp, patch.object(codex_delivery.subprocess, "run", refused):
            with self.assertRaises(DeliveryError) as caught:
                codex_delivery.grant_user_access(Path(tmp), windows=True)
        self.assertEqual(caught.exception.code, "STATE_ACCESS_FAILED")

    def test_local_mcp_says_what_to_do_when_its_state_cannot_be_opened(self) -> None:
        import sqlite3
        with patch.object(local, "LocalStore", side_effect=sqlite3.OperationalError("unable to open database file")):
            with self.assertRaises(SystemExit) as caught:
                local._open_store()
        self.assertIn("call-bridge-setup enable", str(caught.exception))
        self.assertIn("unable to open database file", str(caught.exception))


class ReceiverReloadTest(unittest.TestCase):
    def test_macos_reinstall_waits_for_the_old_agent_to_be_gone_before_registering(self) -> None:
        calls: list[str] = []
        still_there = {"n": 2}

        def run(command, accept=(0,)):
            calls.append(command[1])
            code = 0
            if command[1] == "print":
                code = 0 if still_there["n"] > 0 else 113
                still_there["n"] -= 1
            return subprocess.CompletedProcess(command, code, "", "")

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"CALL_BRIDGE_STATE": tmp}), \
             patch.object(Path, "home", return_value=Path(tmp)), patch.object(receiver, "_run", run), \
             patch.object(receiver.os, "getuid", return_value=501, create=True), \
             patch.object(receiver.time, "sleep", lambda _s: None), \
             patch.object(receiver, "state", return_value={"registered": True, "running": True}):
            self.assertEqual(receiver.install("darwin"), {"registered": True, "running": True})
            self.assertTrue((Path(tmp) / "Library/LaunchAgents/dev.kitepon.call-bridge.receiver.plist").is_file())
        self.assertEqual(calls, ["bootout", "print", "print", "print", "bootstrap"])


class ReceiverLimitsTest(unittest.TestCase):
    def test_file_limit_is_raised_and_never_lowered(self) -> None:
        import resource
        calls: list[tuple[int, int]] = []
        with patch.object(resource, "getrlimit", return_value=(256, resource.RLIM_INFINITY)), \
             patch.object(resource, "setrlimit", side_effect=lambda _kind, value: calls.append(value)):
            receiver.raise_file_limit()
        self.assertEqual(calls, [(4096, resource.RLIM_INFINITY)])
        calls.clear()
        with patch.object(resource, "getrlimit", return_value=(256, 1024)), \
             patch.object(resource, "setrlimit", side_effect=lambda _kind, value: calls.append(value)):
            receiver.raise_file_limit()
        self.assertEqual(calls, [(1024, 1024)])
        calls.clear()
        with patch.object(resource, "getrlimit", return_value=(65536, 65536)), \
             patch.object(resource, "setrlimit", side_effect=lambda _kind, value: calls.append(value)):
            receiver.raise_file_limit()
        self.assertEqual(calls, [])

    def test_store_closes_its_connection_after_each_use(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = local.LocalStore(Path(tmp))
            with store.connect() as db:
                db.execute("SELECT 1").fetchone()
            with self.assertRaises(Exception):
                db.execute("SELECT 1")  # 閉じた接続は使えない

    def test_receiver_survives_a_round_in_which_the_store_cannot_be_read(self) -> None:
        import sqlite3
        rounds = {"n": 0}

        class Store:
            def __init__(self, _root):
                pass

            def resume(self):
                return 0

            def active(self):
                rounds["n"] += 1
                if rounds["n"] == 1:
                    raise sqlite3.OperationalError("unable to open database file")
                return []

            def unknown_channels(self):
                return []

            def receipt_sessions(self):
                return []

        class Quiet:
            def __init__(self, _store, receiver=False):
                pass

            async def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"CALL_BRIDGE_STATE": tmp}), \
             patch.object(local, "LocalStore", Store), patch.object(local, "Watchers", Quiet), \
             patch.object(receiver, "_SCAN_SECONDS", 0.01):
            asyncio.run(receiver.run(scans=2))
        self.assertEqual(rounds["n"], 2)


class HarnessSetupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {"CALL_BRIDGE_STATE": self.tmp.name, "CURSOR_HOME": self.tmp.name,
                                      "CALL_BRIDGE_TOKEN": "secret-token"})
        env.start()
        self.addCleanup(env.stop)
        self.commands: list[list[str]] = []
        self.registered = False

    def _run(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        if command[2] == "add":
            self.registered = True
        if command[2] == "remove":
            self.registered = False
        shown = "call-bridge: python -m call_bridge.local" if self.registered and command[2] in ("get", "list") else ""
        return subprocess.CompletedProcess(command, 0 if command[2] != "get" or self.registered else 1, shown, "")

    def test_cursor_gains_one_entry_and_keeps_the_rest(self) -> None:
        file = Path(self.tmp.name) / "mcp.json"
        file.write_text(json.dumps({"mcpServers": {"other": {"url": "https://example.test/mcp"}}, "extra": 1}),
                        encoding="utf-8")
        enabled = harness_setup.enable("cursor")  # 配送のパッケージが無い端末でも、登録は済む
        self.assertEqual((enabled["harness"], enabled["status"], enabled["delivery"]), ("cursor", "registered", "manual"))
        saved = json.loads(file.read_text(encoding="utf-8"))
        self.assertEqual(saved["extra"], 1)
        self.assertEqual(saved["mcpServers"]["other"], {"url": "https://example.test/mcp"})
        self.assertEqual(saved["mcpServers"]["call-bridge"], {"command": sys.executable, "args": ["-m", "call_bridge.local"]})
        self.assertEqual(json.loads((Path(self.tmp.name) / "auth.json").read_text(encoding="utf-8")), {"token": "secret-token"})
        self.assertEqual(harness_setup.disable("cursor")["status"], "not_registered")
        self.assertEqual(list(json.loads(file.read_text(encoding="utf-8"))["mcpServers"]), ["other"])

    def test_broken_cursor_file_is_left_untouched(self) -> None:
        file = Path(self.tmp.name) / "mcp.json"
        file.write_text("{壊れた", encoding="utf-8")
        with self.assertRaises(DeliveryError) as caught:
            harness_setup.enable("cursor")
        self.assertEqual((caught.exception.code, file.read_text(encoding="utf-8")), ("HARNESS_CONFIG_INVALID", "{壊れた"))

    def test_claude_code_and_grok_are_registered_through_their_own_cli(self) -> None:
        with patch.object(harness_setup.shutil, "which", side_effect=lambda name: f"/bin/{name}"):
            self.assertEqual(harness_setup.enable("claude-code", self._run)["status"], "registered")
            self.assertEqual(self.commands[1], ["/bin/claude", "mcp", "add", "--scope", "user", "call-bridge", "--",
                                                sys.executable, "-m", "call_bridge.local"])
            self.commands.clear()
            self.assertEqual(harness_setup.enable("grok", self._run)["status"], "registered")
            self.assertEqual(self.commands[1], ["/bin/grok", "mcp", "add", "--scope", "user", "call-bridge",
                                                sys.executable, "--", "-m", "call_bridge.local"])
            self.assertEqual(harness_setup.disable("grok", self._run)["status"], "not_registered")

    def test_without_a_token_nothing_is_registered(self) -> None:
        with patch.dict(os.environ, {"CALL_BRIDGE_TOKEN": ""}), self.assertRaises(DeliveryError) as caught:
            harness_setup.enable("cursor")
        self.assertEqual(caught.exception.code, "BRIDGE_TOKEN_MISSING")
        self.assertFalse((Path(self.tmp.name) / "mcp.json").exists())
        with patch.object(harness_setup.shutil, "which", return_value=None):
            self.assertEqual(harness_setup.status("grok"), {"harness": "grok", "status": "unavailable"})
        with self.assertRaises(DeliveryError):
            harness_setup.enable("codex")


class HiddenChildTest(unittest.IsolatedAsyncioTestCase):
    """Windows の常駐の受け取り係は console を持たない。動いている間に起こす子で、端末の窓を出さない。"""

    def test_the_setting_is_only_for_windows(self) -> None:
        self.assertEqual(hidden_child(windows=True), {"creationflags": 0x08000000})
        self.assertEqual(hidden_child(windows=False), {})

    async def test_every_child_started_while_running_carries_the_setting(self) -> None:
        seen: list[object] = []

        async def refuse(*_args: object, **kwargs: object) -> None:
            seen.append(kwargs.get("creationflags"))
            raise OSError("no child in a test")

        marker = {"creationflags": 7}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"CALL_BRIDGE_STATE": tmp, "CALL_BRIDGE_THROUGHLINE": "throughline"}), \
                patch("asyncio.create_subprocess_exec", refuse), \
                patch.object(codex_delivery, "hidden_child", return_value=marker), \
                patch.object(conversation, "hidden_child", return_value=marker), \
                patch.object(codex_delivery, "codex_command", return_value=["codex"]), \
                patch.object(codex_delivery, "_steer_command", return_value=(["steer"], {})), \
                patch.object(codex_delivery, "_steer_arguments", return_value=[]):
            with self.assertRaises(DeliveryError):
                await codex_delivery.CodexRPC(Path(tmp)).__aenter__()   # Codex の App Server
            with self.assertRaises(DeliveryError):
                await codex_delivery.steer(["state"])                    # aiterm-steer-delivery
            self.assertIsNone(await conversation._throughline_json(["auto-handoff", "status", "--json"]))
        self.assertEqual(seen, [7, 7, 7])


if __name__ == "__main__":
    unittest.main()
