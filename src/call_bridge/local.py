"""通話の返信を裏で受信して親へ配送するローカル MCP。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Iterator, Literal
from urllib.parse import urlsplit, urlunsplit
from urllib.request import url2pathname

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.server.fastmcp import Context, FastMCP

from . import aiterm
from . import claude_bg
from . import claude_channel
from . import client_token
from . import conversation as talk
from . import relaunch
from .codex_delivery import (CodexRPC, DeliveryError, codex_home, conversation_missing, hook_delivery_state,
                             private_dir, state_root, submit_reply, verify_parent)

log = logging.getLogger("call_bridge.local")
_DELIVERY_NAMESPACE = uuid.UUID("ddf85db7-8d27-4c57-8ba5-9ad498cd64c9")
_POLL_SECONDS = 2.0
# 返信が来ない通話、または失敗が続く通話は、取りに行く間隔を最大この倍数まで延ばす。返信が来た時に2秒へ戻る。
# 見張りは通話ごとに1本あり、端末に100本ほど残ると、すべてが2秒ごとに認証モジュールへ当たる（2026-11-28 22:30 JST）。
_POLL_BACKOFF_MAX = 8
# 倍数を1段上げるまでの、返信が無い（または失敗した）見回りの回数。
_POLL_BACKOFF_STEP = 5
# 最後に使って（送って・新しい返信を受けて）からこれだけ経った通話は、取りに行く間隔を広く空ける。開いたまま使われない通話は自分では終わらない。
_DORMANT_AFTER_SECONDS = 86400.0
_DORMANT_POLL_SECONDS = 300.0
# 休んでいる見張りが、手元の控えだけを見直す間隔。この端末から送った時と、手放すよう頼まれた時に、ここで気付く。
_DORMANT_SLICE_SECONDS = 5.0
# unknown の通話の取得印を見に行く最初の間。見に行くたびに倍にし、_DORMANT_POLL_SECONDS で止める。
_RECOVER_FIRST_SECONDS = 5.0
# Consecutive polls without a readable token before the watcher gives up
# (about 30 seconds, enough to delete and recreate auth.json by hand).
_TOKEN_READ_ATTEMPTS = 15
# 止まっているかを見直す間隔。会話を読むたびに Codex の App Server を1回起こすので、取りに行く間隔より長くする。
_RECHECK_SECONDS = 30.0
# キューへ入れてから、動いたかを確かめるまで。配送パッケージが寝た会話を起こす（15秒後に見直し、30秒待つ）のを待つ。
_CONFIRM_AFTER_SECONDS = 50.0
# Claude Code の会話へ入れてから、会話へ出たかを確かめるまで。生きている待ち受けは1秒かからずに取り出す。
_CHANNEL_CONFIRM_SECONDS = 10.0
# Claude Code の会話が番の途中で、待ち受けが居ない間は待つ（番の終わりに取り出す）。これより長く誰も取り出さない時は、
# 待ち受けの期限（24時間）が切れたまま止まっている会話として、担当フォルダの席へ渡す。
_CHANNEL_BUSY_SECONDS = 1800.0
# 途中で止められた直後は、Throughline が続きの会話を作っている途中の事がある。これより新しい中断は待つ。
_INTERRUPT_SETTLE_SECONDS = 120.0
# 確かに届けられずに保留した返信を、新しい返信が来なくても試し直すまでの間。席の起動は1回で数分かかるので、間を空ける。
_HOLD_RETRY_SECONDS = 1800.0
# 受け取り係が、ほかの process の握っている通話を握り直すまでに待つ長さ。
_TAKEOVER_SECONDS = 20.0
# 手放すよう頼んでから、鍵が空くのを待つ長さ。握っている見張りは、次の見回りで降りる。返信を渡している最中なら、渡し終えてから降りる。
_YIELD_SECONDS = 30.0
# 鍵が空いたかを見る間隔。
_YIELD_POLL_SECONDS = 1.0
# 1本の通話について、手放すよう頼む回数。これだけ頼んでも握ったままの process は、頼みを読まない作り（0.2.0 より前）。
_TAKEOVER_ATTEMPTS = 3
_MODES = ("queue", "exec", "hosted", "manual", "channel")
# どの process が見張っても同じ届け方。manual は、会話の通話MCPが鍵を持っている事が「会話が生きている」印なので、入らない。
_SHARED_MODES = ("queue", "hosted", "channel")
# 生きている通話の state。yielding は、受け取り係が見張りを握り直している数秒の間だけ。
_LIVE = ("active", "yielding")
_HARNESSES = ("codex", "claude-code", "cursor", "grok")
_DONE = ("submitted", "injected", "relaunched", "fetched")


def _config() -> dict[str, str]:
    file = state_root() / "config.json"
    if not file.exists():
        return {}
    value = json.loads(file.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise DeliveryError("LOCAL_CONFIG_INVALID", "ローカル設定が不正です")
    return value


def _url() -> str:
    url = os.environ.get("CALL_BRIDGE_MCP_URL") or _config().get("mcp_url", "https://call.kitepon.dev/mcp")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc or not parts.path.endswith("/mcp"):
        raise DeliveryError("BRIDGE_URL_INVALID", "CALL_BRIDGE_MCP_URL は /mcp で終わる HTTP URL にしてください")
    return url


def _rest_url(session_id: str) -> str:
    parts = urlsplit(_url())
    prefix = parts.path[:-4]
    return urlunsplit((parts.scheme, parts.netloc, f"{prefix}/v0/sessions/{session_id}/poll", "", ""))


def _headers() -> dict[str, str]:
    # The environment variable wins and is fixed for the life of the process. A token command is
    # resolved into memory and rerun after a 401; auth.json is read on every call so it can be rotated
    # under a running MCP or watcher. auth.json is not read when a token command is configured.
    config = _config()
    if config.get("token_via") == "forwarder":  # the module's loopback forwarder adds the bearer; the client holds none
        return {}
    token_env = config.get("token_env", "CALL_BRIDGE_TOKEN")
    token = os.environ.get(token_env, "").strip()
    command = "" if token else client_token.token_command(config)
    if command:
        token = client_token.command_token(command)
    elif not token and config.get("enabled") is True:
        file = state_root() / "auth.json"
        if file.exists():
            try:
                value = json.loads(file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                raise DeliveryError("BRIDGE_TOKEN_INVALID", "ローカル通話認証を読めません") from error
            if not isinstance(value, dict) or not isinstance(value.get("token"), str):
                raise DeliveryError("BRIDGE_TOKEN_INVALID", "ローカル通話認証の形式が不正です")
            token = value["token"].strip()
    if not token:
        raise DeliveryError("BRIDGE_TOKEN_MISSING", f"{token_env} がありません")
    return {"Authorization": f"Bearer {token}"}


def _claim_session(session_id: str) -> int | None:
    fd = os.open(state_root() / f"{session_id}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


_UNKNOWN_HINT = "操作が済んだかは分かりません。送り直す前に call_info か call_history で確かめてください"


def _transport_failure(error: BaseException) -> BaseException:
    """The MCP client raises HTTP errors inside its TaskGroup; return the single underlying error."""
    while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
        error = error.exceptions[0]
    return error


async def _remote_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    for attempt in range(2):
        try:
            async with streamablehttp_client(_url(), headers=_headers()) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(name, arguments)
            break
        except Exception as raised:
            error = _transport_failure(raised)
            if isinstance(error, httpx.HTTPStatusError):
                status = error.response.status_code
                # A 401 is the bridge refusing the token before any tool runs, so one retry is safe.
                if status == 401 and client_token.forget_token() and attempt == 0:
                    continue
                if status == 401:
                    raise DeliveryError("BRIDGE_UNAUTHORIZED",
                                        "通話のサーバーが合言葉を受け付けません（401）。端末の合言葉を確かめてください") from None
                raise DeliveryError(f"BRIDGE_HTTP_{status}", f"通話のサーバーが {status} を返しました。"
                                    f"{_UNKNOWN_HINT}", outcome_unknown=True) from None
            if isinstance(error, httpx.RequestError):
                raise DeliveryError("BRIDGE_TRANSPORT", f"通話のサーバーとの通信が切れました（{type(error).__name__}）。"
                                    f"{_UNKNOWN_HINT}", outcome_unknown=True) from None
            raise
    if result.isError:
        detail = " ".join(item.text for item in result.content if item.type == "text")
        raise DeliveryError("BRIDGE_TOOL_FAILED", detail or name)
    if isinstance(result.structuredContent, dict):
        return result.structuredContent
    for item in result.content:
        if item.type == "text":
            value = json.loads(item.text)
            if isinstance(value, dict):
                return value
    raise DeliveryError("BRIDGE_RESPONSE_INVALID", f"{name} の応答を認識できません")


def _valid_poll_result(value: Any, session_id: str, party: str, after_seq: int) -> bool:
    if (not isinstance(value, dict) or "error" in value
            or value.get("session_id") != session_id or value.get("party") != party
            or value.get("status") not in ("ringing", "open", "hungup")
            or not isinstance(value.get("messages"), list) or type(value.get("latest_seq")) is not int
            or any(not isinstance(message, dict) or type(message.get("seq")) is not int
                   or message["seq"] <= after_seq or not isinstance(message.get("message"), str)
                   or message.get("from_party") != ("member" if party == "local" else "local")
                   for message in value["messages"])):
        return False
    seqs = [message["seq"] for message in value["messages"]]
    return seqs == sorted(set(seqs)) and value["latest_seq"] == (seqs[-1] if seqs else after_seq)


async def codex_conversation(thread_id: str, home: Path) -> talk.Conversation:
    async with CodexRPC(home) as rpc:
        return await talk.read_conversation(rpc.request, thread_id, conversation_missing)


async def codex_queued(thread_id: str, home: Path, delivery_id: str) -> tuple[bool, talk.Conversation]:
    """この配送の文がまだキューにあるかと、その時の会話の状態。"""
    async with CodexRPC(home) as rpc:
        queued = await talk.queued_entry(rpc.request, thread_id, delivery_id) is not None
        found = await talk.read_conversation(rpc.request, thread_id, conversation_missing)
    return queued, found


async def codex_withdraw(thread_id: str, home: Path, delivery_id: str) -> str:
    """キューの文を取り消す。withdrawn＝取り消した、gone＝もうキューに無い（番になった）、stuck＝残ったまま。"""
    async with CodexRPC(home) as rpc:
        if await talk.withdraw(rpc.request, thread_id, delivery_id):
            return "withdrawn"
        return "gone" if await talk.queued_entry(rpc.request, thread_id, delivery_id) is None else "stuck"


async def fetch_body(session_id: str, seq: int) -> str:
    """取り消した返信の本文を、通話の履歴から読み直す。"""
    url = _rest_url(session_id).removesuffix("/poll") + "/history"
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(url, headers=_headers(), params={"after_seq": seq - 1, "limit": 1})
        response.raise_for_status()
        rows = response.json().get("messages")
    if (not isinstance(rows, list) or len(rows) != 1 or rows[0].get("seq") != seq
            or rows[0].get("from_party") != "member" or not isinstance(rows[0].get("message"), str)):
        raise DeliveryError("BRIDGE_HISTORY_INVALID", "取り消した返信の本文を読み直せません", outcome_unknown=True)
    return rows[0]["message"]


_REPLY_LABELS = {"grokbot": "GrokBot", "bellteam": "BellTeam"}


def reply_text(subscription: dict[str, Any], seq: int, body: str) -> str:
    """返信元の所属を見出しに付ける。所属を記録する前の通話は所属を名乗らない。"""
    label = _REPLY_LABELS.get(subscription.get("member_system"))
    head = f"{label} の返信です。" if label else "通話の返信です。"
    return (f"{head}session_id={subscription['session_id']} seq={seq} "
            f"member={subscription['member_name']}\n\n{body}")


class LocalStore:
    def __init__(self, root: Path):
        self.path = root / "local.sqlite"
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    session_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL,
                    codex_home TEXT NOT NULL, member_name TEXT NOT NULL,
                    after_seq INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'active',
                    last_error TEXT, delivery_mode TEXT NOT NULL DEFAULT 'queue'
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    session_id TEXT NOT NULL, seq INTEGER NOT NULL,
                    delivery_id TEXT NOT NULL, state TEXT NOT NULL,
                    error TEXT, PRIMARY KEY (session_id, seq)
                );
                CREATE TABLE IF NOT EXISTS pending_receipts (
                    session_id TEXT NOT NULL, seq INTEGER NOT NULL, revision TEXT NOT NULL,
                    state TEXT NOT NULL, detail TEXT, conversation TEXT,
                    PRIMARY KEY (session_id, seq)
                );
                CREATE TABLE IF NOT EXISTS relaunches (
                    source TEXT NOT NULL, target TEXT NOT NULL, state TEXT NOT NULL,
                    detail TEXT, at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS superseded_replies (
                    session_id TEXT NOT NULL, seq INTEGER NOT NULL,
                    reason TEXT NOT NULL, at REAL NOT NULL,
                    PRIMARY KEY (session_id, seq)
                );
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(subscriptions)")}
            if "delivery_mode" not in columns:
                db.execute("ALTER TABLE subscriptions ADD COLUMN delivery_mode TEXT NOT NULL DEFAULT 'queue'")
            if "member_system" not in columns:
                db.execute("ALTER TABLE subscriptions ADD COLUMN member_system TEXT")
            if "harness" not in columns:
                db.execute("ALTER TABLE subscriptions ADD COLUMN harness TEXT NOT NULL DEFAULT 'codex'")
            if "cwd" not in columns:
                db.execute("ALTER TABLE subscriptions ADD COLUMN cwd TEXT")
            if "hold_seq" not in columns:
                # 確かに届けられなかった返信の seq。これより新しい返信が来るまで、同じ返信を試し直さない。
                db.execute("ALTER TABLE subscriptions ADD COLUMN hold_seq INTEGER")
            add_used_at = "used_at" not in columns
            if add_used_at:
                db.execute("ALTER TABLE subscriptions ADD COLUMN used_at REAL")
            columns = {row[1] for row in db.execute("PRAGMA table_info(deliveries)")}
            if "confirmed" not in columns:
                # 前からある行は確かめ済みとして扱う。キューへ入れた後の確かめは、新しい配送にだけ行う。
                db.execute("ALTER TABLE deliveries ADD COLUMN confirmed INTEGER NOT NULL DEFAULT 1")
            if "channel_id" not in columns:
                db.execute("ALTER TABLE deliveries ADD COLUMN channel_id TEXT")
            if "at" not in columns:
                db.execute("ALTER TABLE deliveries ADD COLUMN at REAL")
            if add_used_at:
                db.execute("UPDATE subscriptions SET used_at = COALESCE((SELECT MAX(at) FROM deliveries "
                           "WHERE deliveries.session_id = subscriptions.session_id), ?)", (time.time(),))

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """1回の用事ごとに開いて、確定して、閉じる。開いたままにすると、通話の数だけファイルの口を使い続ける。"""
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def add(self, session_id: str, thread_id: str, home: Path, member_name: str,
            delivery_mode: str = "queue", member_system: str | None = None,
            harness: str = "codex", cwd: str | None = None) -> None:
        if delivery_mode not in _MODES:
            raise ValueError(delivery_mode)
        if harness not in _HARNESSES:
            raise ValueError(harness)
        if member_system not in (None, *_REPLY_LABELS):
            raise ValueError(member_system)
        with self.connect() as db:
            db.execute("INSERT INTO subscriptions(session_id, thread_id, codex_home, member_name, delivery_mode, "
                       "member_system, harness, cwd, used_at) VALUES(?,?,?,?,?,?,?,?,?)",
                       (session_id, thread_id, str(home), member_name, delivery_mode, member_system, harness, cwd,
                        time.time()))

    def used(self, session_id: str) -> None:
        """通話を今使った。見張りは普段の間隔へ戻る。"""
        with self.connect() as db:
            db.execute("UPDATE subscriptions SET used_at = ? WHERE session_id = ?", (time.time(), session_id))

    def active(self) -> list[str]:
        with self.connect() as db:
            return [row[0] for row in db.execute("SELECT session_id FROM subscriptions WHERE state = 'active'")]

    def receipt_sessions(self) -> list[str]:
        with self.connect() as db:
            return [row[0] for row in db.execute("SELECT DISTINCT session_id FROM pending_receipts")]

    def pending_receipts(self, session_id: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM pending_receipts WHERE session_id=? ORDER BY seq", (session_id,))]

    def queue_receipt(self, session_id: str, seq: int, state: str,
                      detail: str | None, conversation: str | None) -> None:
        with self.connect() as db:
            # 本文は保存せず、同じ配送の最新通知だけを残す。
            db.execute("INSERT OR REPLACE INTO pending_receipts VALUES(?,?,?,?,?,?)",
                       (session_id, seq, str(uuid.uuid4()), state, detail, conversation))

    def receipt_sent(self, session_id: str, seq: int, revision: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM pending_receipts WHERE session_id=? AND seq=? AND revision=?",
                       (session_id, seq, revision))

    def unknown_channels(self) -> list[str]:
        with self.connect() as db:
            return [row[0] for row in db.execute(
                "SELECT session_id FROM subscriptions WHERE state = 'unknown' AND delivery_mode = 'channel' "
                "AND harness = 'claude-code' AND EXISTS (SELECT 1 FROM deliveries WHERE "
                "deliveries.session_id = subscriptions.session_id AND state IN ('unknown','sending') "
                "AND NOT EXISTS (SELECT 1 FROM superseded_replies s WHERE s.session_id=deliveries.session_id AND s.seq=deliveries.seq))")]

    def resume_fetched(self, subscription: dict[str, Any], reservations: list[dict[str, Any]], fetched: set[int]) -> bool:
        """取得印を観測した後も宛先と予約が同じ時だけ、未確定配送をまとめて取得済みにする。"""
        session_id = subscription["session_id"]
        if ((subscription["state"], subscription["delivery_mode"], subscription["harness"])
                != ("unknown", "channel", "claude-code") or not reservations
                or any(row["seq"] not in fetched or row["delivery_id"] != str(uuid.uuid5(
                    _DELIVERY_NAMESPACE, f"{session_id}:{row['seq']}")) for row in reservations)):
            return False
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM subscriptions WHERE session_id = ?", (session_id,)).fetchone()
            pending = [dict(row) for row in db.execute(
                "SELECT seq,delivery_id,state,error FROM deliveries WHERE session_id = ? "
                "AND state IN ('unknown','sending') AND NOT EXISTS (SELECT 1 FROM superseded_replies s "
                "WHERE s.session_id=deliveries.session_id AND s.seq=deliveries.seq) ORDER BY seq", (session_id,))]
            if current is None or dict(current) != subscription or pending != reservations:
                return False
            # 元errorとcursorを残す。取得済みの間にある未取得返信を飛ばさない。
            db.executemany("UPDATE deliveries SET state = 'fetched' WHERE session_id = ? AND seq = ?",
                           [(session_id, row["seq"]) for row in reservations])
            db.execute("UPDATE subscriptions SET state = 'active', last_error = NULL, hold_seq = NULL "
                       "WHERE session_id = ?", (session_id,))
        return True

    def active_exec(self, thread_id: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM subscriptions WHERE state = 'active' AND delivery_mode = 'exec' "
                              "AND thread_id = ? ORDER BY session_id", (thread_id,)).fetchall()
        return [dict(row) for row in rows]

    def subscription(self, session_id: str) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT * FROM subscriptions WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            raise DeliveryError("CALL_NOT_LOCAL", "この端末で開いた通話ではありません")
        return dict(row)

    def reserve(self, session_id: str, seq: int) -> tuple[str, str]:
        delivery_id = str(uuid.uuid5(_DELIVERY_NAMESPACE, f"{session_id}:{seq}"))
        with self.connect() as db:
            if db.execute("SELECT 1 FROM superseded_replies WHERE session_id = ? AND seq = ?",
                          (session_id, seq)).fetchone():
                return delivery_id, "superseded"
            row = db.execute("SELECT state FROM deliveries WHERE session_id = ? AND seq = ?",
                             (session_id, seq)).fetchone()
            if row is None:
                db.execute("INSERT INTO deliveries(session_id,seq,delivery_id,state,at,channel_id) "
                           "SELECT ?,?,?, 'sending',?, CASE WHEN delivery_mode='channel' THEN thread_id END "
                           "FROM subscriptions WHERE session_id=?",
                           (session_id, seq, delivery_id, time.time(), session_id))
                # 初めて見た返信だけを「使った」と数える。保留した返信の試し直しでは数えない。
                db.execute("UPDATE subscriptions SET used_at = ? WHERE session_id = ?", (time.time(), session_id))
                return delivery_id, "new"
            if row["state"] == "failed":
                # 確かに届けられなかった返信は、新しい返信が来た時にもう一度試せる。
                db.execute("UPDATE deliveries SET state = 'sending', error = NULL,channel_id="
                           "(SELECT CASE WHEN delivery_mode='channel' THEN thread_id END FROM subscriptions WHERE session_id=?) "
                           "WHERE session_id = ? AND seq = ?", (session_id, session_id, seq))
                return delivery_id, "new"
            if row["state"] == "waiting":
                db.execute("UPDATE deliveries SET channel_id=(SELECT CASE WHEN delivery_mode='channel' THEN thread_id END "
                           "FROM subscriptions WHERE session_id=?) WHERE session_id=? AND seq=?", (session_id, session_id, seq))
            return delivery_id, row["state"]

    def supersede(self, subscription: dict[str, Any], deliveries: list[dict[str, Any]],
                  seqs: list[int], reason: str) -> None:
        """見張りの鍵を持つ回復処理だけが呼ぶ。旧配送の成否は変更しない。"""
        session_id = subscription["session_id"]
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM subscriptions WHERE session_id = ?", (session_id,)).fetchone()
            rows = [dict(row) for row in db.execute(
                "SELECT * FROM deliveries WHERE session_id = ? ORDER BY seq", (session_id,))]
            if current is None or dict(current) != subscription or rows != deliveries:
                raise DeliveryError("CALL_CHANGED", "通話か配送が変わりました。失効していません")
            db.executemany("INSERT INTO superseded_replies(session_id,seq,reason,at) VALUES(?,?,?,?)",
                           [(session_id, seq, reason, time.time()) for seq in seqs])
            db.execute("UPDATE subscriptions SET after_seq = ?, hold_seq = NULL WHERE session_id = ?",
                       (max(seqs), session_id))

    def reserved_at(self, session_id: str, seq: int) -> float:
        """この返信を最初に見た時刻。前の版が作った行には無いので、その時は今。"""
        with self.connect() as db:
            row = db.execute("SELECT at FROM deliveries WHERE session_id = ? AND seq = ?", (session_id, seq)).fetchone()
        return row["at"] if row is not None and row["at"] is not None else time.time()

    def submitted(self, session_id: str, seq: int, state: str = "submitted", confirmed: bool = True) -> None:
        """返信の扱いが決まった。confirmed が偽なら、キューが動いたかを後で確かめる。"""
        if state not in _DONE:
            raise ValueError(state)
        with self.connect() as db:
            # 本人取得でunknownを解消しても、元の失敗原因は配送行へ残す。
            db.execute("UPDATE deliveries SET state = ?, error = CASE WHEN state = 'unknown' AND ? = 'fetched' "
                       "THEN error ELSE NULL END, confirmed = MIN(confirmed, ?), at = ? "
                       "WHERE session_id = ? AND seq = ?", (state, state, int(confirmed), time.time(), session_id, seq))
            db.execute("UPDATE subscriptions SET after_seq = MAX(after_seq, ?), last_error = NULL, hold_seq = NULL "
                       "WHERE session_id = ?", (seq, session_id))

    def advance(self, session_id: str, seq: int) -> None:
        """扱いが済んでいる返信の先へ進む。配送の行は変えない。"""
        with self.connect() as db:
            db.execute("UPDATE subscriptions SET after_seq = MAX(after_seq, ?), last_error = NULL WHERE session_id = ?",
                       (seq, session_id))

    def unconfirmed(self, session_id: str) -> list[dict[str, Any]]:
        """キューへ入れたが、動いたかをまだ確かめていない配送。"""
        with self.connect() as db:
            rows = db.execute("SELECT seq, delivery_id, at FROM deliveries WHERE session_id = ? "
                              "AND state = 'submitted' AND confirmed = 0 ORDER BY seq", (session_id,)).fetchall()
        return [dict(row) for row in rows]

    def confirm(self, session_id: str, seq: int, state: str = "submitted") -> None:
        if state not in _DONE:
            raise ValueError(state)
        with self.connect() as db:
            db.execute("UPDATE deliveries SET state = ?, confirmed = 1 WHERE session_id = ? AND seq = ?",
                       (state, session_id, seq))

    def hold(self, session_id: str, seq: int, latest_seq: int, error: str) -> None:
        """確かに届けられなかった。通話の見張りは続け、これより新しい返信が来た時にもう一度試す。"""
        with self.connect() as db:
            db.execute("UPDATE deliveries SET state = 'failed', error = ? WHERE session_id = ? AND seq = ?",
                       (error, session_id, seq))
            db.execute("UPDATE subscriptions SET hold_seq = ?, last_error = ? WHERE session_id = ?",
                       (latest_seq, error, session_id))

    def rewind(self, session_id: str, seq: int, error: str) -> None:
        """先へ進んだ後で、この返信がどこにも入っていないと分かった。新しい返信が来た時に、ここからやり直す。"""
        with self.connect() as db:
            db.execute("UPDATE deliveries SET state = 'failed', error = ?, confirmed = 1 WHERE session_id = ? AND seq = ?",
                       (error, session_id, seq))
            db.execute("UPDATE subscriptions SET hold_seq = after_seq, after_seq = MIN(after_seq, ?), last_error = ? "
                       "WHERE session_id = ?", (seq - 1, error, session_id))

    def failed(self, session_id: str, seq: int, error: str) -> None:
        """この返信はどこにも入っていない。やり直しの時に、もう一度扱う。"""
        with self.connect() as db:
            db.execute("UPDATE deliveries SET state = 'failed', error = ?, confirmed = 1 WHERE session_id = ? AND seq = ?",
                       (error, session_id, seq))

    def requeue(self, session_id: str, seqs: list[int], error: str) -> None:
        """届け先を替えた。前の受け口から取り下げた返信を、新しい届け先へもう一度渡す（見張りが、その seq から扱い直す）。"""
        if not seqs:
            return
        with self.connect() as db:
            for seq in seqs:
                db.execute("UPDATE deliveries SET state = 'failed', error = ?, confirmed = 1 WHERE session_id = ? AND seq = ?",
                           (error, session_id, seq))
            db.execute("UPDATE subscriptions SET after_seq = MIN(after_seq, ?), hold_seq = NULL WHERE session_id = ?",
                       (min(seqs) - 1, session_id))

    def ask_to_yield(self, session_id: str) -> bool:
        """握っている見張りに、手放すよう頼む（active → yielding）。頼めた時に真。

        見張りは、見回りのたびに state を読み、active でなければ降りる（0.2.0 からの作り）。鍵を待っている見張りも降りる。
        yielding は「生きているが、見張りを替えている途中」。届け先の付け替えや引き継ぎは、active と同じに扱う。
        """
        with self.connect() as db:
            return db.execute("UPDATE subscriptions SET state = 'yielding' WHERE session_id = ? AND state = 'active' "
                              f"AND delivery_mode IN ({','.join('?' * len(_SHARED_MODES))})",
                              (session_id, *_SHARED_MODES)).rowcount == 1

    def resume(self, session_id: str | None = None) -> int:
        """手放す頼みを下ろす（yielding → active）。session_id が無ければ全部。戻した数を返す。"""
        with self.connect() as db:
            if session_id is None:
                return db.execute("UPDATE subscriptions SET state = 'active' WHERE state = 'yielding'").rowcount
            return db.execute("UPDATE subscriptions SET state = 'active' WHERE session_id = ? AND state = 'yielding'",
                              (session_id,)).rowcount

    def bound_to(self, harness: str, thread_id: str, session_id: str) -> list[dict[str, Any]]:
        """同じ会話に付いている、生きている通話。会話のIDが無い結び付けは、その通話だけ。"""
        with self.connect() as db:
            if thread_id:
                rows = db.execute("SELECT * FROM subscriptions WHERE state IN ('active', 'yielding') AND harness = ? "
                                  "AND thread_id = ? ORDER BY session_id", (harness, thread_id)).fetchall()
            else:
                rows = db.execute("SELECT * FROM subscriptions WHERE session_id = ?", (session_id,)).fetchall()
        return [dict(row) for row in rows]

    def rebind(self, harness: str, thread_id: str, session_id: str, seat: str, cwd: str) -> int:
        """止まった会話に付いていた通話を、担当フォルダの席へ付け替える。付け替えた数を返す。"""
        with self.connect() as db:
            if thread_id:
                done = db.execute("UPDATE subscriptions SET thread_id = ?, delivery_mode = 'hosted', cwd = ? "
                                  "WHERE state IN ('active', 'yielding') AND harness = ? AND thread_id = ? "
                                  "AND delivery_mode IN ('queue', 'hosted', 'manual', 'channel')",
                                  (seat, cwd, harness, thread_id))
            else:
                done = db.execute("UPDATE subscriptions SET thread_id = ?, delivery_mode = 'hosted', cwd = ? "
                                  "WHERE session_id = ?", (seat, cwd, session_id))
            return done.rowcount

    def follow(self, thread_id: str, successor: str) -> int:
        """引き継ぎが済んだ Codex の会話に付いていた通話を、続きの会話へ付け替える。"""
        with self.connect() as db:
            return db.execute("UPDATE subscriptions SET thread_id = ? WHERE state IN ('active', 'yielding') "
                              "AND harness = 'codex' AND delivery_mode = 'queue' AND thread_id = ?",
                              (successor, thread_id)).rowcount

    def adopt(self, session_id: str, thread_id: str, home: Path, cwd: str | None) -> None:
        """新しい Codex の会話が、通話を自分へ付け替える。"""
        with self.connect() as db:
            db.execute("UPDATE subscriptions SET thread_id = ?, codex_home = ?, cwd = COALESCE(?, cwd), harness = 'codex', "
                       "delivery_mode = 'queue', state = 'active', last_error = NULL, hold_seq = NULL, used_at = ? "
                       "WHERE session_id = ?", (thread_id, str(home), cwd, time.time(), session_id))

    def adopt_channel(self, session_id: str, channel_id: str, cwd: str | None, harness: str = "claude-code") -> None:
        """新しい会話（Claude Code・Cursor・Grok）が、通話を自分の受け口へ付け替える。"""
        if harness not in _HARNESSES:
            raise ValueError(harness)
        with self.connect() as db:
            db.execute("UPDATE subscriptions SET thread_id = ?, codex_home = '.', cwd = COALESCE(?, cwd), "
                       "harness = ?, delivery_mode = 'channel', state = 'active', last_error = NULL, "
                       "hold_seq = NULL, used_at = ? WHERE session_id = ?",
                       (channel_id, cwd, harness, time.time(), session_id))

    def note_relaunch(self, source: str, target: str, state: str, detail: str | None) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO relaunches(source, target, state, detail, at) VALUES(?,?,?,?,?)",
                       (source, target, state, detail, time.time()))

    def relaunches(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("SELECT source, target, state, detail, at FROM relaunches ORDER BY rowid DESC LIMIT ?",
                              (limit,)).fetchall()
        return [dict(row) for row in rows]

    def relaunched_at(self, source: str, target: str) -> float | None:
        """この届け先から、その渡し先へ渡し終えた（started）一番新しい時刻。無ければ None。"""
        with self.connect() as db:
            row = db.execute("SELECT MAX(at) FROM relaunches WHERE source = ? AND target = ? AND state = 'started'",
                             (source, target)).fetchone()
        return row[0] if row is not None else None

    def defer(self, session_id: str, seq: int) -> None:
        with self.connect() as db:
            db.execute("UPDATE deliveries SET state = 'waiting', error = NULL WHERE session_id = ? AND seq = ?",
                       (session_id, seq))

    def stop(self, session_id: str, state: str, error: str | None = None, seq: int | None = None) -> None:
        with self.connect() as db:
            db.execute("UPDATE subscriptions SET state = ?, last_error = ? WHERE session_id = ?",
                       (state, error, session_id))
            if seq is not None:
                db.execute("UPDATE deliveries SET state = ?, error = ? WHERE session_id = ? AND seq = ?",
                           (state, error, session_id, seq))

    def transport_error(self, session_id: str, detail: str | None) -> None:
        with self.connect() as db:
            db.execute("UPDATE subscriptions SET last_error = ? WHERE session_id = ?", (detail, session_id))

    def status(self, session_id: str) -> dict[str, Any]:
        subscription = self.subscription(session_id)
        with self.connect() as db:
            rows = db.execute("SELECT seq, delivery_id, state, error FROM deliveries WHERE session_id = ? ORDER BY seq",
                              (session_id,)).fetchall()
            superseded = [dict(row) for row in db.execute(
                "SELECT seq,reason,at FROM superseded_replies WHERE session_id = ? ORDER BY seq", (session_id,))]
        # yielding は見張りを替えている数秒の間だけ。通話の持ち主から見れば、生きている。
        state = "active" if subscription["state"] == "yielding" else subscription["state"]
        return {"state": state, "after_seq": subscription["after_seq"],
                "last_error": subscription["last_error"], "harness": subscription["harness"],
                "delivery_mode": subscription["delivery_mode"], "conversation": subscription["thread_id"],
                "deliveries": [dict(row) for row in rows], "superseded_replies": superseded}

    async def delivery_status(self, session_id: str) -> dict[str, Any]:
        """キューの受付後に hook が取り出し中・中断した配送を、その状態で示す。"""
        subscription = self.subscription(session_id)
        status = self.status(session_id)
        if subscription["harness"] != "codex":
            return status
        for delivery in status["deliveries"]:
            if delivery["state"] == "submitted":
                hook_state = await hook_delivery_state(subscription["thread_id"], Path(subscription["codex_home"]),
                                                       delivery["delivery_id"])
                if hook_state:
                    delivery["state"] = hook_state
                    delivery["error"] = "CODEX_HOOK_DELIVERY_UNCONFIRMED" if hook_state == "unknown" else None
        return status


class Watchers:
    def __init__(self, store: LocalStore, receiver: bool = False):
        self.store = store
        # 常駐の受け取り係か。自分で取りに来る会話の通話は、その会話の MCP が鍵を持っている間は会話が生きている。
        # 受け取り係が鍵を取れた時は、会話が終わっている。
        self.receiver = receiver
        self.tasks: dict[str, asyncio.Task[None]] = {}
        # 会話の状態を見直す時刻（通話ごと）。見直すたびに App Server を起こすので、間を空ける。
        self.recheck_at: dict[str, float] = {}
        # 保留した返信を試し直す時刻（通話ごと）。受け取り係が起き直した時は、すぐ1回試す。
        self.hold_retry_at: dict[str, float] = {}
        # unknown の通話の取得印を次に見に行く時刻と、その次までの間。見張りは見回りごとに終わるので、_finished では消さない。
        self.recover_at: dict[str, tuple[float, float]] = {}

    def start(self, session_id: str, claimed: int | None = None) -> None:
        """claimed は、通話を開いた会話が先に取っておいた鍵。"""
        if session_id in self.tasks:
            if claimed is not None:
                os.close(claimed)
            return
        task = asyncio.create_task(self.watch(session_id, claimed))
        self.tasks[session_id] = task
        task.add_done_callback(lambda done: self._finished(session_id, done))

    def _finished(self, session_id: str, task: asyncio.Task[None]) -> None:
        self.tasks.pop(session_id, None)
        self.recheck_at.pop(session_id, None)
        if not task.cancelled() and task.exception() is not None:
            log.exception("reply watch failed for %s", session_id, exc_info=task.exception())

    async def close(self) -> None:
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)

    async def watch(self, session_id: str, claimed: int | None = None) -> None:
        fd = claimed if claimed is not None else _claim_session(session_id)
        waiting_since, asked = time.monotonic(), 0
        while fd is None:
            await asyncio.sleep(_POLL_SECONDS)
            subscription = self.store.subscription(session_id)
            if subscription["state"] != "active":
                return
            fd = _claim_session(session_id)
            if (fd is None and self.receiver and subscription["delivery_mode"] in _SHARED_MODES
                    and asked < _TAKEOVER_ATTEMPTS and time.monotonic() - waiting_since >= _TAKEOVER_SECONDS):
                asked += 1
                fd = await self._take_over(session_id)
                waiting_since = time.monotonic()
                if fd is None and asked == _TAKEOVER_ATTEMPTS:
                    log.warning("call %s stays with a process that does not let go of it", session_id)
        try:
            await self._watch_claimed(session_id)
        finally:
            os.close(fd)

    async def _take_over(self, session_id: str) -> int | None:
        """ほかの process が握っている通話を、手放させて握る。握れた時は鍵を返す。

        通話の見張りは、鍵を先に取った process が続ける。会話の中の通話MCPは、起きた時の版のまま何日も動くので、
        受け取り係が起き直すたびに、待っていた古い版の process が鍵を取り、その通話だけ古い作りで扱われていた
        （2026-10-12 に Mac で、10/11 と 10/6 に起きた process が 50 本を握り、Node の場所が変わった後の返信を渡せなかった）。
        受け取り係は、パッケージを入れ直すたびに起き直す。受け取り係が居る端末では、受け取り係が見張る。
        """
        if not self.store.ask_to_yield(session_id):
            return None
        fd = None
        try:
            deadline = time.monotonic() + _YIELD_SECONDS
            while fd is None and time.monotonic() < deadline:
                await asyncio.sleep(_YIELD_POLL_SECONDS)
                fd = _claim_session(session_id)
        finally:
            # 頼んだまま終わると、だれも見張らない通話が残る。握れなくても、止められても、必ず下ろす。
            self.store.resume(session_id)
        if fd is not None:
            log.info("call %s is now watched by the receiver", session_id)
        return fd

    async def _watch_claimed(self, session_id: str) -> None:
        token_failures = 0
        unauthorized = False
        quiet = 0

        async def pause() -> None:
            nonlocal quiet
            quiet += 1
            row = self.store.subscription(session_id)
            if row["used_at"] is None:  # 前の版の process が、控えの列を足した後に開いた通話
                self.store.used(session_id)
            elif time.time() - row["used_at"] >= _DORMANT_AFTER_SECONDS:
                deadline = time.monotonic() + _DORMANT_POLL_SECONDS * random.uniform(1.0, 1.5)
                while (left := deadline - time.monotonic()) > 0:
                    await asyncio.sleep(min(left, _DORMANT_SLICE_SECONDS))
                    current = self.store.subscription(session_id)
                    if current["used_at"] != row["used_at"]:
                        quiet = 0
                        return
                    if current["state"] != row["state"]:
                        return
                return
            # 揺らぎ: 受け取り係の起動で全部の見張りが同時に動き出し、拍が揃ったまま一斉に当たる（110本の同時 poll で 403/502/503）。
            await asyncio.sleep(_POLL_SECONDS * min(_POLL_BACKOFF_MAX, 1 + quiet // _POLL_BACKOFF_STEP)
                                * random.uniform(1.0, 1.5))
        async with httpx.AsyncClient(timeout=10) as client:
            while True:
                # 結び付けは、同じ会話に付いたほかの通話の見張りが付け替える事がある。毎回読み直す。
                subscription = self.store.subscription(session_id)
                recoverable = (self.receiver and subscription["state"] == "unknown"
                               and subscription["delivery_mode"] == "channel"
                               and subscription["harness"] == "claude-code")
                if not recoverable:
                    self.recover_at.pop(session_id, None)
                if (subscription["state"] != "active" and not recoverable
                        and not self.store.pending_receipts(session_id)):
                    return
                # Read the token per poll so a rotated auth.json reaches a long-lived watcher.
                # A replacement in progress can leave it briefly unreadable; only a lasting
                # failure stops the watch.
                try:
                    headers = _headers()
                except (DeliveryError, ValueError, OSError) as exc:
                    token_failures += 1
                    detail = str(exc) if isinstance(exc, DeliveryError) else f"LOCAL_CONFIG_INVALID: {exc}"
                    if token_failures >= _TOKEN_READ_ATTEMPTS:
                        if subscription["state"] == "active":
                            self.store.stop(session_id, "failed", detail)
                        return
                    if subscription["state"] == "active":
                        self.store.transport_error(session_id, detail)
                    log.warning("reply watch token unreadable for %s: %s", session_id, exc)
                    await asyncio.sleep(_POLL_SECONDS)
                    continue
                token_failures = 0
                report = _Reporter(client, headers, session_id, self.store)
                await report.flush()
                if recoverable:
                    if not (await self._recover_fetched(subscription, client)
                            or await self._recover_emitted(subscription, report)):
                        return
                    continue
                if subscription["state"] != "active":
                    # 終端済み通話は通知だけ再送する。本文のpoll・配送や再開は行わない。
                    if not self.store.pending_receipts(session_id):
                        return
                    await asyncio.sleep(_POLL_SECONDS)
                    continue
                params: dict[str, Any] = {"party": "local", "after_seq": subscription["after_seq"]}
                if subscription["delivery_mode"] in ("manual", "channel"):
                    # 読むだけ。既読の印は、会話が自分で取りに来た時に付く（取りに来た返信は、重ねて渡さない）。
                    params["peek"] = "1"
                started = time.monotonic()
                try:
                    response = await client.get(_rest_url(session_id), headers=headers, params=params)
                    response.raise_for_status()
                    value = response.json()
                    if not isinstance(value, dict) or value.get("ok") is not True or not isinstance(value.get("messages"), list):
                        raise DeliveryError("BRIDGE_POLL_INVALID", "通話の受信応答が不正です")
                    self.store.transport_error(session_id, None)
                    unauthorized = False
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 401 and not unauthorized:
                        # Rerun the token command (or reread auth.json) and poll once more before failing.
                        unauthorized = True
                        client_token.forget_token()
                        self.store.transport_error(session_id, "BRIDGE_POLL_HTTP_401")
                        await asyncio.sleep(_POLL_SECONDS)
                        continue
                    if exc.response.status_code < 500:
                        self.store.stop(session_id, "failed", f"BRIDGE_POLL_HTTP_{exc.response.status_code}")
                        return
                    self.store.transport_error(session_id, f"BRIDGE_POLL_HTTP_{exc.response.status_code}")
                    log.warning("reply watch server error for %s: %s", session_id, exc)
                    await pause()
                    continue
                except httpx.RequestError as exc:
                    self.store.transport_error(session_id, "BRIDGE_POLL_TRANSPORT")
                    log.warning("reply watch transport error for %s: type=%s elapsed=%.3f",
                                session_id, type(exc).__name__, time.monotonic() - started)
                    await pause()
                    continue
                except (DeliveryError, json.JSONDecodeError) as exc:
                    self.store.stop(session_id, "failed", str(exc))
                    return
                messages = value["messages"]
                if messages:
                    quiet = 0
                for message in messages:
                    if (not isinstance(message, dict) or not isinstance(message.get("seq"), int)
                            or message["seq"] <= subscription["after_seq"] or not isinstance(message.get("message"), str)):
                        self.store.stop(session_id, "failed", "BRIDGE_MESSAGE_INVALID")
                        return
                hold = subscription["hold_seq"]
                if messages and (hold is None or messages[-1]["seq"] > hold or self._hold_due(session_id)) \
                        and self._due(session_id):
                    report = _Reporter(client, headers, session_id, self.store)
                    for message in messages:
                        outcome = await self._handle(subscription, message, messages[-1]["seq"], report)
                        if outcome == "stop":
                            return
                        if outcome != "next":
                            break
                        # この返信で席へ付け替えた時は、続きの返信をその席へ送る。
                        subscription = self.store.subscription(session_id)
                await self._confirm_queued(session_id, _Reporter(client, headers, session_id, self.store))
                if value.get("status") == "hungup" and not self.store.unconfirmed(session_id):
                    # 終わった通話に新しい返信は来ない。渡し終えたか、届けられないと決まった時に見張りを閉じる。
                    current = self.store.subscription(session_id)
                    if current["state"] != "active":
                        return
                    if not messages or current["after_seq"] >= messages[-1]["seq"] or current["hold_seq"] is not None:
                        self.store.stop(session_id, "closed", current["last_error"])
                        if current["delivery_mode"] == "channel":
                            # 開いたままの channel があると、会話の待ち受けが残り続ける。
                            try:
                                await claude_channel.close(current["thread_id"])
                            except DeliveryError as exc:
                                log.warning("channel for %s was not closed: %s", session_id, exc)
                        return
                await pause()

    async def _recover_emitted(self, subscription: dict[str, Any], report: "_Reporter") -> bool:
        session_id = subscription["session_id"]
        with self.store.connect() as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM deliveries WHERE session_id=? "
                    "AND state IN ('unknown','sending') AND NOT EXISTS (SELECT 1 FROM superseded_replies s "
                    "WHERE s.session_id=deliveries.session_id AND s.seq=deliveries.seq) ORDER BY seq", (session_id,))]
        if not rows:
            return False
        channels = []
        try:
            for row in rows:
                if row['delivery_id'] != str(uuid.uuid5(_DELIVERY_NAMESPACE, f"{session_id}:{row['seq']}")):
                    return False
                channel = await claude_channel.emitted_channel(row['delivery_id'], row['channel_id'])
                if channel is None:
                    return False
                channels.append(channel)
        except DeliveryError:
            return False
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT * FROM subscriptions WHERE session_id=?', (session_id,)).fetchone()
            pending = [dict(row) for row in db.execute("SELECT * FROM deliveries WHERE session_id=? "
                       "AND state IN ('unknown','sending') AND NOT EXISTS (SELECT 1 FROM superseded_replies s "
                       "WHERE s.session_id=deliveries.session_id AND s.seq=deliveries.seq) ORDER BY seq", (session_id,))]
            if current is None or dict(current) != subscription or pending != rows:
                return False
            # 出力済みの確証で再送せず再開する。元のerror/atとcursorは残す。
            db.executemany("UPDATE deliveries SET state='submitted',confirmed=1,channel_id=? "
                           "WHERE session_id=? AND seq=?", [(channel, session_id, row['seq'])
                           for row, channel in zip(rows, channels)])
            db.execute("UPDATE subscriptions SET state='active',last_error=NULL WHERE session_id=?", (session_id,))
        for row, channel in zip(rows, channels):
            await report(row['seq'], 'started', None, f'claude:{channel}')
        return True

    async def _recover_fetched(self, subscription: dict[str, Any], client: httpx.AsyncClient) -> bool:
        session_id = subscription["session_id"]
        with self.store.connect() as db:
            reservations = [dict(row) for row in db.execute(
                "SELECT seq,delivery_id,state,error FROM deliveries WHERE session_id=? "
                "AND state IN ('unknown','sending') AND NOT EXISTS (SELECT 1 FROM superseded_replies s "
                "WHERE s.session_id=deliveries.session_id AND s.seq=deliveries.seq) ORDER BY seq", (session_id,))]
        if not reservations:
            return False
        # ここで待つと通話の鍵を握り続けるので、時刻が来るまでは取りに行かずに終わる。
        due, gap = self.recover_at.get(session_id, (0.0, _RECOVER_FIRST_SECONDS))
        if time.monotonic() < due:
            return False
        self.recover_at[session_id] = (time.monotonic() + gap, min(gap * 2, _DORMANT_POLL_SECONDS))
        after_seq = min(row["seq"] for row in reservations) - 1
        try:
            headers = _headers()
            response = await client.get(_rest_url(session_id), headers=headers,
                                        params={"party": "local", "after_seq": after_seq, "peek": "1"})
            response.raise_for_status()
            value = response.json()
            if not _valid_poll_result(value, session_id, "local", after_seq) or value.get("ok") is not True:
                return False
        except (httpx.HTTPError, DeliveryError, ValueError, OSError):
            return False
        fetched = {message["seq"] for message in value["messages"] if message.get("fetched") is True}
        if not self.store.resume_fetched(subscription, reservations, fetched):
            return False
        report = _Reporter(client, headers, session_id, self.store)
        for row in reservations:
            await report(row["seq"], "fetched", None, None)
        log.info("call %s resumes after normal retrieval of %s reserved replies", session_id, len(reservations))
        return True

    def _due(self, session_id: str) -> bool:
        return time.monotonic() >= self.recheck_at.get(session_id, 0.0)

    def _hold_due(self, session_id: str) -> bool:
        """保留した返信を試し直す時か。新しい返信だけを出口にすると、相手が送り直さない返信は届かないまま残る。"""
        return time.monotonic() >= self.hold_retry_at.get(session_id, 0.0)

    def _later(self, session_id: str) -> str:
        self.recheck_at[session_id] = time.monotonic() + _RECHECK_SECONDS
        return "wait"

    async def _handle(self, subscription: dict[str, Any], message: dict[str, Any], latest_seq: int,
                      report: "_Reporter") -> str:
        """返信を1通扱う。next＝次へ進む、wait＝後でもう一度見る、stop＝見張りを止めた。"""
        session_id, seq = subscription["session_id"], message["seq"]
        delivery_id, state = self.store.reserve(session_id, seq)
        if state in (*_DONE, "superseded"):
            self.store.advance(session_id, seq)
            return "next"
        if subscription["delivery_mode"] in ("channel", "manual") and message.get("fetched") is True:
            self.store.submitted(session_id, seq, "fetched")
            await report(seq, "fetched", None, None)
            return "next"
        if state not in ("new", "waiting"):
            self.store.stop(session_id, "unknown", "DELIVERY_PREVIOUSLY_STARTED", seq)
            await report(seq, "unknown", "DELIVERY_PREVIOUSLY_STARTED", None)
            return "stop"
        text = reply_text(subscription, seq, message["message"])
        try:
            mode = subscription["delivery_mode"]
            if mode == "manual":
                return await self._manual(subscription, message, text, report)
            if mode == "hosted":
                return await self._hosted(subscription, seq, text, report)
            if mode == "channel":
                return await self._channel(subscription, message, delivery_id, text, report)
            return await self._queue(subscription, seq, delivery_id, text, report)
        except DeliveryError as exc:
            if exc.code == "RELAUNCH_BUSY":
                self.store.defer(session_id, seq)
                return "wait"
            if exc.outcome_unknown:
                self.store.stop(session_id, "unknown", str(exc), seq)
                log.error("reply delivery unknown for %s seq=%s: %s", session_id, seq, exc)
                await report(seq, "unknown", str(exc), None)
                return "stop"
            # 確かに届けていない。通話の見張りは続け、次の返信が来た時にもう一度試す。
            self.store.hold(session_id, seq, latest_seq, str(exc))
            self.hold_retry_at[session_id] = time.monotonic() + _HOLD_RETRY_SECONDS
            log.error("reply delivery failed for %s seq=%s: %s", session_id, seq, exc)
            await report(seq, "failed", str(exc), None)
            return "wait"

    async def _queue(self, subscription: dict[str, Any], seq: int, delivery_id: str, text: str,
                     report: "_Reporter") -> str:
        """Codex の会話の公式キューへ入れる。止まっている会話なら、続きの会話か担当フォルダの席へ渡す。"""
        session_id, home = subscription["session_id"], Path(subscription["codex_home"])
        found = await codex_conversation(subscription["thread_id"], home)
        if not found.exists or found.turn == "interrupted":
            handoff = await talk.handoff_state(subscription["thread_id"])
            if handoff.current:
                # Throughline が続きの会話へ乗り換えている。同じ会話に付いた通話ごと、そこへ付け替える。
                # この返信は、次に取りに行った時に続きの会話へ入れる。
                self.store.follow(subscription["thread_id"], handoff.current)
                self.store.defer(session_id, seq)
                return "wait"
            if handoff.in_flight or (found.exists and found.idle_seconds < _INTERRUPT_SETTLE_SECONDS):
                # 続きを作っている途中。出来上がるのを待つ（席を立てると、続きが2つになる）。
                self.store.defer(session_id, seq)
                return self._later(session_id)
            if handoff.stopped:
                # 引き継ぎが途中で止まっている。Throughline がやり直せば続きが出来るので、席は立てない。
                raise DeliveryError("HANDOFF_STOPPED", f"Throughline の引き継ぎが止まっています（{handoff.stopped}）")
            reason = "途中で止められていて、続きの会話がありません" if found.exists else "会話が見つかりません"
            return await self._hand_over({**subscription, "cwd": subscription["cwd"] or found.cwd}, seq, [text],
                                         reason, report)
        receipt = await submit_reply(subscription["thread_id"], home, delivery_id, text)
        if receipt == "deferred":
            self.store.defer(session_id, seq)
            return "wait"
        injected = receipt == "injected"
        self.store.submitted(session_id, seq, "injected" if injected else "submitted", confirmed=injected)
        await report(seq, "submitted", None, f"codex:{subscription['thread_id']}")
        return "next"

    async def _hosted(self, subscription: dict[str, Any], seq: int, text: str, report: "_Reporter") -> str:
        """担当フォルダの席へ送る。席が動いていなければ、同じ名前で立て直す。"""
        seat = subscription["thread_id"]
        reason = "席が動いていませんでした"
        async with aiterm.connect() as terminal:
            if seat in await terminal.sessions():
                successor = await relaunch.seat_handed_off(terminal, seat, subscription["harness"])
                if not successor:
                    await terminal.send(seat, text, preface=aiterm.seat_preface(subscription["harness"]))
                    self.store.submitted(subscription["session_id"], seq)
                    await report(seq, "submitted", None, f"hosted:{seat}")
                    return "next"
                # 席の中身は、引き継がれた後の会話。入れても何も出来ないので、席を立て直して渡す（hand_over が閉じて立てる）。
                reason = f"席の会話は Throughline に引き継がれていました（後継 {successor[:8]}）"
        return await self._hand_over(subscription, seq, [text], reason, report)

    async def _channel(self, subscription: dict[str, Any], message: dict[str, Any], delivery_id: str, text: str,
                       report: "_Reporter") -> str:
        """生きている Claude Code の会話へ入れる。会話の hook が取り出して、止まっている会話を起こす。"""
        session_id, seq = subscription["session_id"], message["seq"]
        with self.store.connect() as db:
            channel = db.execute('SELECT channel_id FROM deliveries WHERE session_id=? AND seq=?',
                                 (session_id, seq)).fetchone()['channel_id']
        if not channel:
            raise DeliveryError('CHANNEL_BINDING_MISSING', '配送先の予約がありません')  # 送る前の失敗。次の返信で予約し直す
        subscription = {**subscription, 'thread_id': channel}
        successor = await self._retired(subscription)
        if successor:
            # Throughline に引き継がれて止まった会話。ここへ入れると、道具を使えない会話が起きて文で答えるだけになり、
            # 送った側には「届いた」と見えたまま何も進まない（2026-10-11 に fox で続いた）。入れずに、後継が通話を使うのを待つ
            # （使えば届け先が後継へ付き、この返信もそこへ渡る）。待っても使わなければ、担当フォルダの席へ渡す。
            if time.time() - self.store.reserved_at(session_id, seq) < _CHANNEL_BUSY_SECONDS:
                self.store.defer(session_id, seq)
                return self._later(session_id)
            return await self._hand_over(
                subscription, seq, [text],
                f"会話は Throughline に引き継がれました（後継 {successor[:8]}）。後継が通話を使いませんでした", report)
        try:
            await claude_channel.send(channel, delivery_id, text)
        except DeliveryError as exc:
            if exc.outcome_unknown:
                raise
            if exc.code in ("CHANNEL_CLOSED", "CHANNEL_UNKNOWN"):
                # 会話が終わった時に、hook が channel を閉じている。本文は入っていない。
                reason = "通話を開いた会話が終わっていました"
            elif exc.code == "CHANNEL_DELIVERY_DUPLICATE":
                # この返信は、もう受け口に入っている。もう一度は入れない。
                if (await claude_channel.delivery_state(channel, delivery_id))[0] != "withdrawn":
                    # 前の送信が、入れた後で誤りを返していた。出たかを確かめる流れへ進む（そこで started か席かが決まる）。
                    self.store.submitted(session_id, seq, confirmed=False)
                    await report(seq, "submitted", None, f"{_channel_label(subscription)}:{channel}")
                    return "next"
                # 前に入れて取り下げた返信（席へ渡せなかった時のやり直し）。
                reason = "会話が返信を取り出しませんでした"
            else:
                raise
            # 席へ渡すのは、まだ確かめていない前の返信の扱いが決まってから（順番を保つ）。
            if self.store.unconfirmed(session_id):
                self.store.defer(session_id, seq)
                return "wait"
            waiting, unanswered = await self._wake(subscription, reason)
            if waiting:
                # 止められていた会話を起こした。この返信は、会話が通話を引き取った後に、新しい受け口から渡る。
                self.store.defer(session_id, seq)
                return self._later(session_id)
            return await self._hand_over(subscription, seq, [text], unanswered or reason, report)
        self.store.submitted(session_id, seq, confirmed=False)
        await report(seq, "submitted", None, f"{_channel_label(subscription)}:{channel}")
        return "next"

    async def _retired(self, subscription: dict[str, Any]) -> str | None:
        """受け口の会話が Throughline に引き継がれて止まっていれば、後継の番号。分からない時は None（今までどおり渡す）。"""
        if subscription["harness"] != "claude-code":
            return None
        try:
            session = await claude_channel.owner(subscription["thread_id"])
        except DeliveryError:
            return None
        if not session:
            return None
        return talk.claude_retired(await talk.claude_handoff(session))

    async def _in_turn(self, subscription: dict[str, Any]) -> bool:
        """受け口の会話（Claude Code）が、今、番の途中だと確かめられた時だけ真。読めない時は偽（今までどおりに扱う）。"""
        if subscription["harness"] != "claude-code":
            return False
        try:
            conversation = await claude_channel.owner(subscription["thread_id"])
        except DeliveryError:
            return False
        return bool(conversation) and await claude_bg.in_turn(conversation) is True

    async def _wake(self, subscription: dict[str, Any], reason: str) -> tuple[bool, str | None]:
        """受け口の会話が、Claude Code に止められた裏の会話なら、同じ会話のまま起こす。

        返りの1つ目が真なら、起こした（または、起こした会話が通話を引き取るのを待っている）。返信は渡さずに待つ。
        偽なら、担当フォルダの席へ渡す。2つ目は、起こして待っても引き取らなかった時の、席へ渡す理由。
        役と記憶は会話にある。席（別の会話）へ渡すと、通話の履歴から役を読み直す事になり、同じフォルダの別の役と
        同じ席に重なる（2026-10-11 に fox で、Windows のベルの通話が、リヴァリンと話していた席へ入った）。
        """
        if subscription["harness"] != "claude-code" or subscription["delivery_mode"] != "channel":
            return False, None
        try:
            conversation = await claude_channel.owner(subscription["thread_id"])
        except DeliveryError:
            return False, None
        found = await claude_bg.background(conversation) if conversation else None
        if found is None:
            return False, None
        source, target = relaunch.source_key(subscription), f"claude-bg:{conversation}"
        woken = self.store.relaunched_at(source, target)
        if woken is not None:
            # この受け口の会話は、もう起こしてある。起きている間は、通話を引き取るのを待つ（もう一度起こすと写しが出来る）。
            if found.running and time.time() - woken < _CHANNEL_BUSY_SECONDS:
                return True, None
            return False, "起こした会話が通話を引き取りませんでした"
        if not found.retired:
            # 動いているのに受け口が閉じている（アプリで開き直した会話など）か、仕事の途中で人が止めた会話。起こす相手ではない。
            return False, None
        calls = [call["session_id"] for call in
                 self.store.bound_to("claude-code", subscription["thread_id"], subscription["session_id"])]
        with relaunch.seat_lock(f"wake-{conversation}"):
            if self.store.relaunched_at(source, target) is not None:
                return True, None  # 同じ会話に付いたほかの通話の見張りが、今起こした
            self.store.note_relaunch(source, target, "starting", reason)
            try:
                started = await claude_bg.wake(found, calls)
            except DeliveryError as exc:
                self.store.note_relaunch(source, target, "failed", str(exc))
                log.warning("stopped conversation %s was not woken: %s", conversation, exc)
                return False, None
            if not started:
                # 命令は流れたが、起きた印を読めなかった。起きたかは、次に一覧を読んだ時に分かる（動いていなければ席へ渡す）。
                log.warning("wake of %s could not be confirmed from claude's output; checking the list next", conversation)
            elif not conversation.startswith(started):
                # 一覧を読んだ後に、ほかの誰かが同じ会話を開いた。Claude Code は写しを立てる。知らせは写しへ入っている。
                log.warning("conversation %s was already running; Claude Code started a copy %s", conversation, started)
            self.store.note_relaunch(source, target, "started", f"{reason}（起きた会話 {started or '確かめ中'}）")
        return True, None

    async def _manual(self, subscription: dict[str, Any], message: dict[str, Any], text: str,
                      report: "_Reporter") -> str:
        """自分で取りに来る会話。待っても取りに来なければ、担当フォルダの席へ渡す。"""
        session_id, seq = subscription["session_id"], message["seq"]
        if not self.receiver:
            # この MCP を起こした会話が生きている。返信は会話が call_poll で取りに来る。
            self.store.defer(session_id, seq)
            return self._later(session_id)
        return await self._hand_over(subscription, seq, [text], "通話を開いた会話が終わっていました", report)

    async def _hand_over(self, subscription: dict[str, Any], seq: int, texts: list[str], reason: str,
                         report: "_Reporter") -> str:
        seat = await relaunch.hand_over(self.store, subscription, texts, reason)
        self.store.submitted(subscription["session_id"], seq, "relaunched")
        await report(seq, "relaunched", reason, f"hosted:{seat}")
        return "next"

    async def _confirm_queued(self, session_id: str, report: "_Reporter") -> None:
        """キューへ入れた返信が動いたかを確かめる。動かないキューに残った返信は取り消して、席へ渡す。"""
        subscription = self.store.subscription(session_id)
        channel = subscription["delivery_mode"] == "channel"
        after = _CHANNEL_CONFIRM_SECONDS if channel else _CONFIRM_AFTER_SECONDS
        waiting = [row for row in self.store.unconfirmed(session_id) if time.time() - (row["at"] or 0.0) >= after]
        if not waiting or not self._due(session_id):
            return
        if channel:
            await self._confirm_channel(subscription, waiting, report)
            return
        if subscription["delivery_mode"] != "queue":
            # 付け替えが済んでいる。前の会話のキューは、もうこの通話の物ではない。
            for row in waiting:
                self.store.confirm(session_id, row["seq"])
            return
        thread_id, home = subscription["thread_id"], Path(subscription["codex_home"])
        seq = waiting[0]["seq"]
        taken_out = None  # キューから取り消した返信の seq。ここから先の失敗だけが「どこにも入っていない」
        try:
            for row in waiting:
                seq, delivery_id = row["seq"], row["delivery_id"]
                queued, found = await codex_queued(thread_id, home, delivery_id)
                if not queued:
                    self.store.confirm(session_id, seq)
                    await report(seq, "started", None, f"codex:{thread_id}")
                    continue
                if found.turn == "running" or (found.turn == "interrupted"
                                               and found.idle_seconds < _INTERRUPT_SETTLE_SECONDS):
                    self._later(session_id)  # 番の終わりにキューが渡す。中断の直後は、続きの会話を待つ
                    return
                # 寝たまま起きない・途中で止められた。このキューは人が入力するまで動かない。
                handoff = (await talk.handoff_state(thread_id) if found.turn == "interrupted" or not found.exists
                           else talk.Handoff())
                if handoff.in_flight:
                    self._later(session_id)  # 続きを作っている途中。キューの文は Throughline が扱う
                    return
                # 取り消した後で読み直しに失敗すると、返信がどこにも残らない。先に本文を読んでから取り消す。
                try:
                    body = await fetch_body(session_id, seq)
                except (httpx.HTTPError, json.JSONDecodeError) as exc:
                    log.warning("queued reply body for %s seq=%s was not reread: type=%s",
                                session_id, seq, type(exc).__name__)
                    self._later(session_id)
                    return
                withdrawn = await codex_withdraw(thread_id, home, delivery_id)
                if withdrawn == "gone":  # 見ている間に番になった
                    self.store.confirm(session_id, seq)
                    await report(seq, "started", None, f"codex:{thread_id}")
                    continue
                if withdrawn != "withdrawn":
                    raise DeliveryError("CODEX_QUEUE_WITHDRAW_UNCONFIRMED", "キューからの取り消しを確かめられません",
                                        outcome_unknown=True)
                taken_out = seq
                text = reply_text(subscription, seq, body)
                if handoff.current:
                    self.store.follow(thread_id, handoff.current)
                    await submit_reply(handoff.current, home, delivery_id, text)
                    self.store.submitted(session_id, seq, "submitted", confirmed=False)
                    await report(seq, "submitted", "引き継ぎ先の会話へ入れ直しました", f"codex:{handoff.current}")
                    return
                if handoff.stopped:
                    raise DeliveryError("HANDOFF_STOPPED",
                                        f"Throughline の引き継ぎが止まっています（{handoff.stopped}）")
                reason = ("途中で止められていて、続きの会話がありません" if found.turn == "interrupted"
                          else "会話が寝たままで、起こせませんでした")
                seat = await relaunch.hand_over(self.store, {**subscription, "cwd": subscription["cwd"] or found.cwd},
                                                [text], reason)
                self.store.confirm(session_id, seq, "relaunched")
                await report(seq, "relaunched", reason, f"hosted:{seat}")
                return
        except DeliveryError as exc:
            if exc.code == "RELAUNCH_BUSY" and taken_out != seq:
                return
            log.error("queued reply for %s seq=%s could not be confirmed: %s", session_id, seq, exc)
            if exc.outcome_unknown:
                self.store.stop(session_id, "unknown", str(exc), seq)
                await report(seq, "unknown", str(exc), None)
                return
            if taken_out != seq:
                # キューを読む所で失敗した（時間切れなど）。返信はキューに在るか、もう番へ入っている。
                # 何も変えていないので、届いていないとは決めない。後でもう一度確かめる。
                # （2026-10-13 Mac：番へ入って答えも返った返信を、読みの時間切れで「渡し直し待ち」に書き直していた。）
                self._later(session_id)
                return
            # キューから取り消した後で、席へも入らなかった。次の返信が来た時か、間を空けて、この返信からもう一度渡す。
            self.store.rewind(session_id, seq, str(exc))
            self.hold_retry_at[session_id] = time.monotonic() + _HOLD_RETRY_SECONDS
            await report(seq, "failed", str(exc), None)


    async def _confirm_channel(self, subscription: dict[str, Any], waiting: list[dict[str, Any]],
                               report: "_Reporter") -> None:
        """Claude Code の会話へ入れた返信が、会話へ出たかを確かめる。誰も取り出さない返信は取り下げて、席へ渡す。"""
        session_id, channel = subscription["session_id"], subscription["thread_id"]
        seq = waiting[0]["seq"]
        withdrawn: list[int] = []
        reason = "通話を開いた会話が終わっていました"
        try:
            for row in waiting:
                seq, delivery_id = row["seq"], row["delivery_id"]
                try:
                    state, alive = await claude_channel.delivery_state(channel, delivery_id)
                except DeliveryError as exc:
                    if exc.code != "CHANNEL_UNKNOWN":
                        raise
                    state, alive = None, False
                if state == "emitted" or state is None:
                    # None は、付け替える前の会話へ入れた返信。前の channel は、もうこの通話の物ではない。
                    self.store.confirm(session_id, seq)
                    if state:
                        await report(seq, "started", None, f"{_channel_label(subscription)}:{channel}")
                    continue
                if state == "unknown":
                    raise DeliveryError("CLAUDE_CHANNEL_DELIVERY_UNCONFIRMED", "会話へ出たかを確かめられません",
                                        outcome_unknown=True)
                if state == "queued":
                    if not withdrawn and alive and time.time() - (row["at"] or 0.0) < _CHANNEL_BUSY_SECONDS:
                        self._later(session_id)  # 番の途中。番の終わりに、会話の待ち受けが取り出す
                        return
                    if not withdrawn and alive and await self._in_turn(subscription):
                        # 待つ長さを過ぎても、会話は番の途中。働いている会話の横に席を立てない。
                        # 番の終わりか、会話が通話の道具を使った時に、会話の待ち受けが取り出す。
                        # （2026-10-13 fox：長い番でコードを書いていた会話の横に席が立ち、同じ作業フォルダで2つの会話が動いた。）
                        self._later(session_id)
                        return
                    if alive:
                        reason = "会話が返信を取り出さないまま止まっています"
                    if not await claude_channel.withdraw(channel, delivery_id):
                        state = "sending"  # 見ている間に取り出された
                if state == "sending":
                    if withdrawn:
                        break  # 取り下げた分を先に席へ渡す。残りは次に見た時に確かめる
                    self._later(session_id)
                    return
                withdrawn.append(seq)  # queued を取り下げた、または前に取り下げてある（席へ渡せなかった時のやり直し）
            if not withdrawn:
                return
            seq = withdrawn[0]
            waiting, unanswered = await self._wake(subscription, reason)
            if waiting:
                # 止められていた会話を起こした。取り下げた返信は、会話が通話を引き取った後に、新しい受け口から渡る。
                self.store.requeue(session_id, withdrawn, "止まっていた会話を起こしました")
                self._later(session_id)
                return
            # 取り下げた返信は、まとめて1回で席へ渡す。1通ずつ渡すと、2通目より後が前の channel に残る。
            texts = [reply_text(subscription, each, await fetch_body(session_id, each)) for each in withdrawn]
            seat = await relaunch.hand_over(self.store, subscription, texts, unanswered or reason)
            for each in withdrawn:
                self.store.confirm(session_id, each, "relaunched")
                await report(each, "relaunched", reason, f"hosted:{seat}")
        except DeliveryError as exc:
            if exc.code == "RELAUNCH_BUSY":
                return
            log.error("channel reply for %s seq=%s could not be confirmed: %s", session_id, seq, exc)
            if exc.outcome_unknown:
                self.store.stop(session_id, "unknown", str(exc), seq)
                await report(seq, "unknown", str(exc), None)
                return
            if not withdrawn:
                # 状態を読めなかっただけ。何も動かしていないので、後でもう一度読む。
                self.store.transport_error(session_id, str(exc))
                self._later(session_id)
                return
            # 取り下げた後で、席へも入らなかった。次の返信が来た時か、間を空けて、取り下げた返信からもう一度渡す。
            self.store.rewind(session_id, withdrawn[0], str(exc))
            self.hold_retry_at[session_id] = time.monotonic() + _HOLD_RETRY_SECONDS
            for each in withdrawn[1:]:
                self.store.failed(session_id, each, str(exc))
            await report(withdrawn[0], "failed", str(exc), None)


def _channel_label(subscription: dict[str, Any]) -> str:
    """通話のサーバーへ知らせる、届け先の種類。claude:<受け口>、cursor:<受け口>、grok:<受け口>。"""
    return {"claude-code": "claude"}.get(subscription["harness"], subscription["harness"])


class _Reporter:
    """端末の側が返信をどう扱ったかを、通話のサーバーへ知らせる。知らせの失敗では配送を止めない。"""

    def __init__(self, client: httpx.AsyncClient, headers: dict[str, str], session_id: str, store: LocalStore):
        self.client, self.headers, self.session_id, self.store = client, headers, session_id, store
        self.url = _rest_url(session_id).removesuffix("/poll") + "/receipts"

    async def __call__(self, seq: int, state: str, detail: str | None, conversation: str | None) -> None:
        self.store.queue_receipt(self.session_id, seq, state, detail, conversation)
        await self.flush()

    async def flush(self) -> None:
        for row in self.store.pending_receipts(self.session_id):
            started = time.monotonic()
            try:
                response = await self.client.post(self.url, headers=self.headers, json={
                    key: row[key] for key in ("seq", "state", "detail", "conversation")})
                response.raise_for_status()
                if response.json().get("ok") is not True:
                    raise ValueError("receipt response was not accepted")
            except (httpx.HTTPError, ValueError, AttributeError) as exc:
                log.warning("receipt for %s seq=%s was not stored: type=%s elapsed=%.3f",
                            self.session_id, row["seq"], type(exc).__name__, time.monotonic() - started)
                return
            self.store.receipt_sent(self.session_id, row["seq"], row["revision"])


def _open_store() -> LocalStore:
    try:
        return LocalStore(state_root())
    except (sqlite3.Error, OSError) as exc:
        # 控えを開けないと、合言葉も読めない。何が要るかを、起こした側の記録に残してから終わる。
        raise SystemExit(
            f"call-bridge: この端末の控え（{Path(os.environ.get('CALL_BRIDGE_STATE', '~/.grokbot-bridge')).expanduser()}）"
            f"を開けません（{exc}）。call-bridge-setup enable を流し直すと、今の利用者が開けるように直します。") from exc


store = _open_store()
watchers = Watchers(store)


def _launch_exec_watcher(session_id: str) -> None:
    directory = state_root() / "workers"
    private_dir(directory)
    log_path = directory / f"{session_id}.log"
    options: dict[str, Any] = {"stdin": subprocess.DEVNULL,
                               "env": {**os.environ, "CALL_BRIDGE_STATE": str(state_root())}}
    if os.name == "nt":
        options["creationflags"] = (subprocess.DETACHED_PROCESS |
                                    subprocess.CREATE_NEW_PROCESS_GROUP |
                                    subprocess.CREATE_BREAKAWAY_FROM_JOB)
    else:
        options["start_new_session"] = True
    try:
        with open(log_path, "ab") as log_file:
            subprocess.Popen([sys.executable, "-m", "call_bridge.exec_watcher", session_id],
                             stdout=log_file, stderr=log_file, **options)
    except OSError as exc:
        raise DeliveryError("LOCAL_WATCHER_UNAVAILABLE", "通話の受信プロセスを起動できません") from exc


def _start_watch(session_id: str, claimed: int | None = None) -> None:
    subscription = store.subscription(session_id)
    mode = subscription["delivery_mode"]
    # exec の親へは、次のプロンプトの hook が渡す。自分で取りに来る会話の通話は、開いた会話と受け取り係だけが見る。
    if mode in ("queue", "hosted", "channel") or (mode == "manual" and (claimed is not None or watchers.receiver)):
        watchers.start(session_id, claimed)
    elif claimed is not None:
        os.close(claimed)


@asynccontextmanager
async def _lifespan(_server: FastMCP) -> AsyncIterator[None]:
    for session_id in set(store.active() + store.receipt_sessions()):
        _start_watch(session_id)
    try:
        yield
    finally:
        await watchers.close()


mcp = FastMCP("grokbot-bridge-local", instructions=(
    "届ける相手は、橋の call_directory で選び、call_open で開き、call_send で直接届ける。"
    "GrokBot にも BellTeam にも、この順で届く。"
    "local として call_send する時は sender_name を渡す。本文の冒頭には、オーナー本人ではない旨が付く。"
    "call_open は、GrokBot または BellTeam の返信をこの端末で受け取ります。"
    "親が Codex の時は、返信を親のタスクへ自動で渡します。親は call_poll や待機ループを実行せず、作業を続けるかターンを終えてください。"
    "親が Claude Code の時も、hook が入っていれば自動で渡します（call_open の結果の parent_delivery.state が watching）。"
    "止まっている会話は返信で起き、作業中の会話にはその番へ入ります。call_poll や待機は要りません。"
    "親が Cursor・Grok の時は、parent_delivery.state が wait になります。返信を待つ時は、parent_delivery.wait_command を"
    "背景の process として動かし、終わったら出力を読んでください（deliveries に返信の本文）。次の返信も待つ時は、同じ命令をもう一度動かします。"
    "Cursor は、作業中なら次の道具の返りに返信が差し込まれます。"
    "parent_delivery.state が manual の時（配送のパッケージや hook の無い端末）は自動では渡しません。"
    "call_poll で取りに来てください。会話が終わった後に届いた返信は、同じフォルダの席（Aiterm）へ渡されます。"
    "通話を引き継いだ時は、call_history で前のやりとりを読めます。"
    "前の会話が開いた通話も、今の会話が call_send か call_poll で使えば、以後の返信は今の会話へ届きます（call_adopt は要りません）。"
), lifespan=_lifespan)


def _harness(name: str | None) -> str | None:
    """MCP の clientInfo.name から、親のハーネスを決める。"""
    if name == "codex-mcp-client":
        return "codex"
    if name == "claude-code":
        return "claude-code"
    if name is None:
        return None
    if name == "cursor-vscode" or name.startswith("cursor-vscode ") or name == "Cursor":
        return "cursor"
    return "grok" if "grok" in name.lower() else None


def _parent(ctx: Context) -> tuple[str, Path]:
    params = ctx.session.client_params
    name = params.clientInfo.name if params is not None else None
    meta = ctx.request_context.meta
    thread_id = (meta.model_extra or {}).get("threadId") if meta is not None else None
    if name != "codex-mcp-client" or not isinstance(thread_id, str):
        raise DeliveryError("PARENT_UNSUPPORTED", "Codex 親のタスクIDを取得できません")
    return thread_id, codex_home()


def _parent_harness(ctx: Context) -> str:
    params = ctx.session.client_params
    harness = _harness(params.clientInfo.name if params is not None else None)
    if harness is None:
        raise DeliveryError("PARENT_UNSUPPORTED", "親のハーネスを見分けられません（Codex・Claude Code・Cursor・Grok）")
    return harness


async def _claude_channel(ctx: Context) -> dict[str, str] | str:
    """道具を呼んだ Claude Code の会話に channel を開く。開けない時は理由を返す（会話が自分で取りに来る形にする）。"""
    params = ctx.session.client_params
    meta = ctx.request_context.meta
    try:
        return await claude_channel.open_channel(params.clientInfo.name if params is not None else None,
                                                 dict(meta.model_extra or {}) if meta is not None else {})
    except DeliveryError as exc:
        return str(exc)


def _waiting(channel: dict[str, str], harness: str, folder: str | None) -> dict[str, Any]:
    """Cursor・Grok の会話へ返す、待ち受けの案内。steer_channel は、Cursor の hook が受け口を会話へ結ぶ印。"""
    note = ("返信を待つ時は、wait_command を背景の process として動かし、終わったら出力を読んでください。"
            "出力は1行の JSON で、deliveries に返信の本文が入ります。読んだ後に次の返信も待つ時は、"
            "同じ wait_command（出力の next_wait_process と同じ物）をもう一度背景で動かしてください。"
            "call_poll を繰り返す必要はありません。番を終える前に待ち受けを張っておくと、返信が来た時にこの会話へ届きます。")
    if harness == "cursor":
        note += "作業中は、次の道具の返りに返信が差し込まれます。"
    return {"steer_channel": {"channel_id": channel["channel_id"]},
            "parent_delivery": {"state": "wait", "harness": harness, "folder": folder,
                                "wait_command": channel["wait"], "note": note}}


async def _wait_channel(ctx: Context) -> dict[str, str] | str:
    """道具を呼んだ Cursor・Grok の会話に、待ち受けの命令で受け取る受け口を開く。開けない時は理由を返す。"""
    params = ctx.session.client_params
    try:
        return await claude_channel.open_wait(params.clientInfo.name if params is not None else None)
    except DeliveryError as exc:
        return str(exc)


async def _move_to_channel(previous: dict[str, Any], channel_id: str, folder: str | None, harness: str = "claude-code") -> None:
    """通話の届け先を、新しい受け口（道具を呼んだ会話）へ替える。

    前の受け口に並んだまま読まれていない返信は、取り下げて、新しい届け先へもう一度渡す。そのままにすると、
    前の会話（止まっている・引き継がれた）の受け口に残り、だれにも届かない（2026-10-11 に fox で起きた）。
    取り下げられなかった返信は、前の会話がもう取り出している。重ねては渡さない。
    """
    session_id = previous["session_id"]
    carried: list[int] = []
    if previous["delivery_mode"] == "channel" and previous["thread_id"] != channel_id:
        for row in store.unconfirmed(session_id):
            try:
                if await claude_channel.withdraw(previous["thread_id"], row["delivery_id"]):
                    carried.append(row["seq"])
            except DeliveryError as exc:
                # 前の受け口を読めない。今までどおり（前の会話へ渡した物として扱う）。
                log.warning("unread reply for %s seq=%s was not carried over: %s", session_id, row["seq"], exc)
    store.adopt_channel(session_id, channel_id, folder, harness)
    store.requeue(session_id, carried, "届け先の会話が替わりました")
    if carried:
        log.info("call %s carries %s unread replies over to the new conversation", session_id, len(carried))


async def _follow_speaker(session_id: str, ctx: Context | None) -> dict[str, Any] | None:
    """通話を使った会話（送った・取りに来た会話）へ、返信の届け先を合わせる。

    会話は、起こし直しや引き継ぎで替わる。替わった会話が通話を使った時に、命令を足さなくても返信がその会話へ届くようにする。
    通話を開いた端末の、生きている通話だけ。合わせられない時（hook が無い、配送のパッケージが無いなど）は何もしない。
    ここでの失敗で、道具の本来の仕事（送る・取りに行く）は止めない。
    Cursor・Grok の会話には、道具の返りに足す待ち受けの案内を返す（ほかは None）。
    """
    if ctx is None:
        return None
    try:
        harness = _parent_harness(ctx)
        subscription = store.subscription(session_id)
        if subscription["state"] == "closed":
            return None
        if harness in ("cursor", "grok"):
            folder = subscription["cwd"]
            if (subscription["delivery_mode"] == "channel" and subscription["harness"] == harness
                    and subscription["state"] in _LIVE):
                try:
                    info = await claude_channel.wait_info(subscription["thread_id"])
                except DeliveryError:
                    info = {}
                if info.get("closed") is False and isinstance(info.get("wait"), str):
                    return _waiting({"channel_id": subscription["thread_id"], "wait": info["wait"]}, harness, folder)
            opened = await _wait_channel(ctx)
            if not isinstance(opened, dict):
                return None
            folder = await _parent_folder(ctx)
            await _move_to_channel(subscription, opened["channel_id"], folder, harness)
            _start_watch(session_id)
            log.info("call %s now follows the %s conversation that used it", session_id, harness)
            return _waiting(opened, harness, folder)
        if harness == "codex":
            thread_id, home = _parent(ctx)
            if (subscription["harness"] == "codex" and subscription["thread_id"] == thread_id
                    and subscription["delivery_mode"] in ("queue", "exec") and subscription["state"] in _LIVE):
                return None
            if await verify_parent(thread_id, home) == "exec":
                return None  # codex exec の親へは、次のプロンプトの hook が渡す。付け替えない
            store.adopt(session_id, thread_id, home, await _codex_folder(thread_id, home))
        else:
            params, meta = ctx.session.client_params, ctx.request_context.meta
            channel = subscription["thread_id"] if subscription["delivery_mode"] == "channel" else None
            mine = await claude_channel.own(params.clientInfo.name if params is not None else None,
                                            dict(meta.model_extra or {}) if meta is not None else {}, channel)
            if (channel and mine.get("channel_open") is True and mine.get("channel_session") == mine.get("session_id")
                    and subscription["state"] in _LIVE):
                return None  # もうこの会話に付いている
            opened = await _claude_channel(ctx)
            if not isinstance(opened, dict):
                return None
            await _move_to_channel(subscription, opened["channel_id"], await _parent_folder(ctx))
        _start_watch(session_id)
        log.info("call %s now follows the %s conversation that used it", session_id, harness)
    except DeliveryError as exc:
        log.info("call %s was not moved to the conversation that used it: %s", session_id, exc)
    return None


async def _parent_folder(ctx: Context) -> str:
    """親が作業しているフォルダ。親が roots を答える時はその先頭、答えない時はこの MCP が起こされた場所。"""
    try:
        roots = (await ctx.session.list_roots()).roots
    except Exception:  # noqa: BLE001 - roots に対応しない親は多い
        roots = []
    for root in roots:
        uri = str(root.uri)
        if uri.startswith("file://"):
            path = url2pathname(urlsplit(uri).path)
            if Path(path).is_dir():
                return str(Path(path))
    return os.getcwd()


@mcp.tool(description="電話帳を取得")
async def call_directory(query: str | None = None) -> dict[str, Any]:
    return await _remote_tool("call_directory", {"query": query})


@mcp.tool(description="GrokBot または BellTeam のメンバーとの通話を開く。親が Codex と、hook の入った Claude Code なら、"
                      "返信を自動で渡す（parent_delivery.state が watching）。parent_delivery.state が manual の時"
                      "（Cursor・Grok と、hook の無い Claude Code）は call_poll で取りに来る")
async def call_open(local_id: str, local_label: str, member_name: str,
                    purpose: str | None = None,
                    member_system: Literal["grokbot", "bellteam"] = "grokbot",
                    local_system: Literal["local", "grokbot", "bellteam"] | None = None,
                    ctx: Context | None = None) -> dict[str, Any]:
    if ctx is None:
        raise DeliveryError("PARENT_UNAVAILABLE", "親タスクを確認できません")
    harness = _parent_harness(ctx)
    arguments = {
        "local_id": local_id, "local_label": local_label,
        "member_name": member_name, "purpose": purpose,
        "member_system": member_system,
    }
    # Omitted, the bridge uses the token's system (local for the shared token).
    if local_system is not None:
        arguments["local_system"] = local_system
    if harness != "codex":
        folder = await _parent_folder(ctx)
        result = await _remote_tool("call_open", arguments)
        session_id = _session_id(result)
        channel = await _claude_channel(ctx) if harness == "claude-code" else await _wait_channel(ctx)
        if isinstance(channel, dict):
            store.add(session_id, channel["channel_id"], Path(""), member_name, "channel", member_system, harness, folder)
            _start_watch(session_id)
            if harness != "claude-code":
                return {**result, **_waiting(channel, harness, folder)}
            return {**result, "parent_delivery": {
                "state": "watching", "harness": harness, "folder": folder, "conversation": channel["session_id"],
                "note": "返信は、この会話へ自動で入ります。call_poll や待機は要りません。作業を続けるか、ターンを終えてください。"}}
        # 鍵を先に取ってから控えを作る。受け取り係は控えから通話を知るので、会話より先に鍵を取れない。
        claimed = _claim_session(session_id)
        store.add(session_id, "", Path(""), member_name, "manual", member_system, harness, folder)
        _start_watch(session_id, claimed)
        delivery = {
            "state": "manual", "harness": harness, "folder": folder,
            "note": "返信は自動では届きません。call_poll で取りに来てください。この会話が終わった後に届いた返信は、同じフォルダの席へ渡されます。"}
        if channel is not None:
            delivery["reason"] = channel
        return {**result, "parent_delivery": delivery}
    thread_id, home = _parent(ctx)
    source = await verify_parent(thread_id, home)
    result = await _remote_tool("call_open", arguments)
    session_id = _session_id(result)
    store.add(session_id, thread_id, home, member_name,
              "exec" if source == "exec" else "queue", member_system, "codex", await _codex_folder(thread_id, home))
    _start_watch(session_id)
    state = "awaiting_parent_prompt" if source == "exec" else "watching"
    return {**result, "parent_delivery": {"state": state, "thread_id": thread_id}}


async def _codex_folder(thread_id: str, home: Path) -> str | None:
    """会話のフォルダ。席を立て直す時の場所になる。読めなくても通話は開く（立て直す時に会話から読み直す）。"""
    try:
        return (await codex_conversation(thread_id, home)).cwd
    except DeliveryError as exc:
        log.warning("conversation folder for %s was not read: %s", thread_id, exc)
        return None


def _session_id(result: dict[str, Any]) -> str:
    session_id = result.get("session_id")
    if not isinstance(session_id, str):
        raise DeliveryError("BRIDGE_RESPONSE_INVALID", "通話IDを確認できません")
    try:
        uuid.UUID(session_id)
    except ValueError as exc:
        raise DeliveryError("BRIDGE_RESPONSE_INVALID", "通話IDが不正です") from exc
    return session_id


@mcp.tool(description="この端末で開いた通話を、今の会話（Codex か、hook の入った Claude Code）へ付け替える。"
                      "前の会話が止まった・引き継いだ時に、新しい会話が呼ぶ。以後の返信はこの会話へ届く。"
                      "通話の session_id は変わらない")
async def call_adopt(session_id: str, ctx: Context | None = None) -> dict[str, Any]:
    if ctx is None:
        raise DeliveryError("PARENT_UNAVAILABLE", "親タスクを確認できません")
    previous = store.subscription(session_id)
    before = {"harness": previous["harness"], "conversation": previous["thread_id"],
              "delivery_mode": previous["delivery_mode"], "state": previous["state"]}
    if _parent_harness(ctx) == "claude-code":
        channel = await _claude_channel(ctx)
        if not isinstance(channel, dict):
            raise DeliveryError("PARENT_UNSUPPORTED", f"この Claude Code の会話へは付け替えられません（{channel}）")
        await _move_to_channel(previous, channel["channel_id"], await _parent_folder(ctx))
        _start_watch(session_id)
        return {"session_id": session_id, "previous": before,
                "parent_delivery": {"state": "watching", "harness": "claude-code", "conversation": channel["session_id"]}}
    thread_id, home = _parent(ctx)
    if await verify_parent(thread_id, home) == "exec":
        raise DeliveryError("PARENT_UNSUPPORTED", "codex exec のタスクへは付け替えられません")
    store.adopt(session_id, thread_id, home, await _codex_folder(thread_id, home))
    _start_watch(session_id)
    return {"session_id": session_id, "previous": before,
            "parent_delivery": {"state": "watching", "thread_id": thread_id}}


@mcp.tool(description="通話へメッセージを送る。call_directory で相手を選び、call_open で開いた通話へ、"
                      "GrokBot にも BellTeam にも直接届く。"
                      "local として送る時は sender_name を指定する。省略時は橋が所属付き接続の登録名か発信者IDの電話帳名で補完する。空欄は拒否する。所属は、橋の接続トークンに結び付いていればそのチームになり、"
                      "別のチームは拒否する。結び付いていない接続では sender_team も必要。"
                      "本文の冒頭に、オーナー本人ではなくそのチームのその人からだと付く。"
                      "返信不要なら reply_required=false。"
                      "Codex か、hook の入った Claude Code の会話が local として送ると、以後の返信はその会話へ届く")
async def call_send(session_id: str, from_party: Literal["local", "member"], message: str,
                    reply_required: bool = True, sender_name: str | None = None,
                    sender_team: str | None = None, ctx: Context | None = None) -> dict[str, Any]:
    extra = await _follow_speaker(session_id, ctx) if from_party == "local" else None
    if from_party == "local":
        try:
            store.used(session_id)
        except sqlite3.Error as exc:  # 控えに書けなくても、送る仕事は止めない
            log.warning("call %s was not marked as used: %s", session_id, exc)
    arguments: dict[str, Any] = {
        "session_id": session_id, "from_party": from_party,
        "message": message, "reply_required": reply_required,
    }
    if sender_name is not None:
        arguments["sender_name"] = sender_name
    if sender_team is not None:
        arguments["sender_team"] = sender_team
    result = await _remote_tool("call_send", arguments)
    return {**result, **extra} if extra else result


@mcp.tool(description="自分宛のメッセージを手動取得。自動配送中の親は通常不要。"
                      "Codex か、hook の入った Claude Code の会話が local として取りに来ると、以後の返信はその会話へ届く")
async def call_poll(session_id: str, party: Literal["local", "member"], after_seq: int = 0,
                    ctx: Context | None = None) -> dict[str, Any]:
    result = await _remote_tool("call_poll", {"session_id": session_id, "party": party, "after_seq": after_seq})
    if "error" in result:
        return result
    if not _valid_poll_result(result, session_id, party, after_seq):
        raise DeliveryError("BRIDGE_RESPONSE_INVALID", "call_poll の応答を認識できません")
    extra = await _follow_speaker(session_id, ctx) if party == "local" else None
    return {**result, **extra} if extra else result


@mcp.tool(description="通話の両方の発言を seq の順に読む（既読にしない）。引き継いだ通話の、前のやりとりを読む時に使う")
async def call_history(session_id: str, after_seq: int = 0, limit: int = 50) -> dict[str, Any]:
    return await _remote_tool("call_history", {"session_id": session_id, "after_seq": after_seq, "limit": limit})


@mcp.tool(description="通話一覧を取得")
async def call_list(party: str | None = None, local_id: str | None = None,
                    member_name: str | None = None, status: str | None = None) -> dict[str, Any]:
    return await _remote_tool("call_list", {"party": party, "local_id": local_id,
                                            "member_name": member_name, "status": status})


@mcp.tool(description="通話を終了")
async def call_hangup(session_id: str, by_party: Literal["local", "member", "ops"],
                      reason: str | None = None) -> dict[str, Any]:
    return await _remote_tool("call_hangup", {"session_id": session_id,
                                              "by_party": by_party, "reason": reason})


@mcp.tool(description="通話の情報を取得")
async def call_info(session_id: str) -> dict[str, Any]:
    result = await _remote_tool("call_info", {"session_id": session_id})
    try:
        result["parent_delivery"] = await store.delivery_status(session_id)
    except DeliveryError as exc:
        if exc.code != "CALL_NOT_LOCAL":
            raise
    return result


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
