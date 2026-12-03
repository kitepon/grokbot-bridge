"""Standard MCP OAuth 2.1 beside the static Bearer tokens (contract: docs/architecture/mcp-oauth.md).

Enabled only when CALL_BRIDGE_OAUTH_ISSUER is set. An OAuth access token becomes a
`system=local` Principal; static tokens never touch this module.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import jwt
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .auth import Principal

ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
CODE_TTL = 600
REQUEST_TTL = 600
MAX_CLIENTS = 200
LOCK_AFTER = 5
LOCK_WINDOW = 900
_LOOPBACK = {"127.0.0.1", "localhost", "[::1]", "::1"}
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_PAGE_HEADERS = {**_NO_STORE, "X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'"}


def hash_passcode(passcode: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(passcode.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def _verify_passcode(stored: str, passcode: str) -> bool:
    try:
        scheme, salt_hex, digest_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(passcode.encode("utf-8"), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
        return hmac.compare_digest(digest, bytes.fromhex(digest_hex))
    except (ValueError, TypeError):
        return False


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _redirect_ok(uri: str) -> bool:
    parts = urlparse(uri)
    if parts.fragment or not parts.hostname:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOOPBACK)


def _err(code: str, detail: str = "", status: int = 400) -> Response:
    return JSONResponse({"error": code, "error_description": detail}, status_code=status, headers=_NO_STORE)


class OAuth:
    def __init__(self, issuer: str, db_path: str, passcode_hash: str = "",
                 access_team: str = "", access_aud: str = "", access_email: str = "") -> None:
        self.issuer = issuer.rstrip("/")
        self.db_path = db_path
        self.passcode_hash = passcode_hash.strip()
        # Cloudflare Access gate: all three set, or none. Set = every /authorize request must carry a valid Access JWT of the Owner.
        self.access_team = access_team.strip().rstrip("/")
        self.access_aud = access_aud.strip()
        self.access_emails = {e.strip().lower() for e in access_email.split(",") if e.strip()}
        if bool(self.access_team) != bool(self.access_aud) or bool(self.access_team) != bool(self.access_emails):
            raise ValueError("CALL_BRIDGE_OAUTH_ACCESS_TEAM, _AUD and _EMAIL must be set together")
        self._jwks = jwt.PyJWKClient(f"{self.access_team}/cdn-cgi/access/certs", cache_keys=True) if self.access_team else None
        self._lock = threading.Lock()
        self._failures: list[float] = []  # shortcut: lockout memory is per process, restart clears it; upgrade if restarts become frequent
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS clients (client_id TEXT PRIMARY KEY, name TEXT NOT NULL,
                    redirect_uris TEXT NOT NULL, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL, challenge TEXT NOT NULL, state TEXT, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS codes (hash TEXT PRIMARY KEY, client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL, challenge TEXT NOT NULL, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS tokens (family TEXT NOT NULL, client_id TEXT NOT NULL,
                    access_hash TEXT PRIMARY KEY, access_exp REAL NOT NULL,
                    refresh_hash TEXT NOT NULL, refresh_exp REAL NOT NULL, refresh_used INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS idx_tokens_refresh ON tokens(refresh_hash);
                """
            )

    @classmethod
    def from_env(cls, default_db: str = "data/oauth.db") -> "OAuth | None":
        issuer = os.environ.get("CALL_BRIDGE_OAUTH_ISSUER", "").strip()
        if not issuer:
            return None
        return cls(issuer, os.environ.get("CALL_BRIDGE_OAUTH_DB", default_db),
                   os.environ.get("CALL_BRIDGE_OAUTH_PASSCODE_HASH", ""),
                   os.environ.get("CALL_BRIDGE_OAUTH_ACCESS_TEAM", ""),
                   os.environ.get("CALL_BRIDGE_OAUTH_ACCESS_AUD", ""),
                   os.environ.get("CALL_BRIDGE_OAUTH_ACCESS_EMAIL", ""))

    def _conn(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    @property
    def resource_metadata_url(self) -> str:
        return f"{self.issuer}/.well-known/oauth-protected-resource"

    def www_authenticate(self) -> str:
        return f'Bearer resource_metadata="{self.resource_metadata_url}"'

    @staticmethod
    def is_oauth_path(path: str) -> bool:
        p = path.rstrip("/")
        return p in ("/register", "/authorize", "/token") or p.startswith("/.well-known/oauth-")

    # --- bearer side -------------------------------------------------------
    def principal(self, token: str) -> Principal | None:
        with self._conn() as db:
            row = db.execute("SELECT client_id FROM tokens WHERE access_hash=? AND access_exp>?",
                             (_sha(token), time.time())).fetchone()
        return Principal(name=f"oauth:{row['client_id'][:8]}", system="local") if row else None

    # --- metadata ----------------------------------------------------------
    def protected_resource(self) -> Response:
        return JSONResponse({"resource": f"{self.issuer}/mcp", "authorization_servers": [self.issuer],
                             "bearer_methods_supported": ["header"]})

    def authorization_server(self) -> Response:
        return JSONResponse({
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token",
            "registration_endpoint": f"{self.issuer}/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "authorization_response_iss_parameter_supported": True,
        })

    # --- registration ------------------------------------------------------
    async def register(self, request: Request) -> Response:
        try:
            body = await request.json()
        except Exception:
            return _err("invalid_client_metadata", "body must be JSON")
        uris = body.get("redirect_uris") if isinstance(body, dict) else None
        if not isinstance(uris, list) or not uris or not all(isinstance(u, str) and _redirect_ok(u) for u in uris):
            return _err("invalid_redirect_uri", "redirect_uris must be https (or loopback http) URLs")
        name = str(body.get("client_name") or "MCP client")[:80]
        now = time.time()
        with self._lock, self._conn() as db:
            db.execute("DELETE FROM clients WHERE created<? AND client_id NOT IN (SELECT client_id FROM tokens)",
                       (now - 7 * 86400,))
            if db.execute("SELECT COUNT(*) FROM clients").fetchone()[0] >= MAX_CLIENTS:
                return _err("temporarily_unavailable", "too many registered clients", 503)
            client_id = secrets.token_urlsafe(18)
            db.execute("INSERT INTO clients VALUES (?,?,?,?)", (client_id, name, json.dumps(uris), now))
        return JSONResponse({"client_id": client_id, "client_name": name, "redirect_uris": uris,
                             "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                             "token_endpoint_auth_method": "none", "client_id_issued_at": int(now)},
                            status_code=201, headers=_NO_STORE)

    def _client(self, db: sqlite3.Connection, client_id: str) -> sqlite3.Row | None:
        return db.execute("SELECT * FROM clients WHERE client_id=?", (client_id,)).fetchone()

    # --- authorize ---------------------------------------------------------
    def _page(self, request_id: str, client_name: str, host: str, message: str = "", status: int = 200) -> Response:
        note = f"<p style='color:#b00'>{html.escape(message)}</p>" if message else ""
        body = (
            "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>CallBridge 接続の承認</title><body style='font-family:sans-serif;max-width:28em;margin:2em auto;padding:0 1em'>"
            f"<h1>CallBridge 接続の承認</h1><p><b>{html.escape(client_name)}</b>（{html.escape(host)}）が"
            "あなたの CallBridge に接続しようとしています。オーナー本人だけが承認できます。</p>" + note +
            "<form method=post action=/authorize>"
            f"<input type=hidden name=request_id value='{html.escape(request_id)}'>"
            + ("<p><input type=password name=passcode placeholder=合言葉 autocomplete=current-password required style='width:100%;font-size:1.1em'></p>"
               if self.passcode_hash else "")
            + "<p><button style='font-size:1.1em'>承認する</button></p></form></body>"
        )
        return HTMLResponse(body, status_code=status, headers=_PAGE_HEADERS)

    def _access_ok(self, request: Request) -> bool:
        """True when no Access gate is set, or the request carries the Owner's valid Cloudflare Access JWT (fails closed)."""
        if self._jwks is None:
            return True
        token = request.headers.get("cf-access-jwt-assertion", "")
        try:
            key = self._jwks.get_signing_key_from_jwt(token).key
            claims = jwt.decode(token, key, algorithms=["RS256"], audience=self.access_aud, issuer=self.access_team,
                                options={"require": ["exp", "iss", "aud"]})
        except Exception:
            return False
        return str(claims.get("email", "")).lower() in self.access_emails

    @staticmethod
    def _access_denied() -> Response:
        return _err("access_denied", "Cloudflare Access sign-in as the owner is required", 403)

    def authorize_get(self, request: Request) -> Response:
        if not self._access_ok(request):
            return self._access_denied()
        q = request.query_params
        with self._conn() as db:
            client = self._client(db, q.get("client_id", ""))
            redirect_uri = q.get("redirect_uri", "")
            if client is None or redirect_uri not in json.loads(client["redirect_uris"]):
                return _err("invalid_request", "unknown client or redirect_uri")
            problem = None
            if q.get("response_type") != "code":
                problem = "unsupported_response_type"
            elif q.get("code_challenge_method") != "S256" or not q.get("code_challenge"):
                problem = "invalid_request"
            if problem:
                return RedirectResponse(self._back(redirect_uri, error=problem, state=q.get("state")), status_code=302)
            now = time.time()
            db.execute("DELETE FROM requests WHERE expires<?", (now,))
            rid = secrets.token_urlsafe(24)
            db.execute("INSERT INTO requests VALUES (?,?,?,?,?,?)",
                       (rid, client["client_id"], redirect_uri, q["code_challenge"], q.get("state"), now + REQUEST_TTL))
        return self._page(rid, client["name"], urlparse(redirect_uri).hostname or "")

    def _back(self, redirect_uri: str, **params: str | None) -> str:
        query = urlencode({k: v for k, v in {**params, "iss": self.issuer}.items() if v})
        return redirect_uri + ("&" if "?" in redirect_uri else "?") + query

    def _locked(self) -> bool:
        now = time.time()
        self._failures = [t for t in self._failures if now - t < LOCK_WINDOW]
        return len(self._failures) >= LOCK_AFTER

    async def authorize_post(self, request: Request) -> Response:
        if not await asyncio.to_thread(self._access_ok, request):
            return self._access_denied()
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8", "replace")).items()}
        now = time.time()
        with self._lock, self._conn() as db:
            row = db.execute("SELECT * FROM requests WHERE id=? AND expires>?", (form.get("request_id", ""), now)).fetchone()
            if row is None:
                return _err("invalid_request", "the approval page expired; start again from the app")
            client = self._client(db, row["client_id"])
            host = urlparse(row["redirect_uri"]).hostname or ""
            if not (self.passcode_hash or self._jwks):
                return _err("access_denied", "owner approval is not configured", 403)
            if not self.passcode_hash:
                pass  # Access alone is the gate; submitting the page is the approval
            elif self._locked():
                return self._page(row["id"], client["name"], host, "失敗が続いたため、しばらく承認できません。", 429)
            elif not _verify_passcode(self.passcode_hash, form.get("passcode", "")):
                self._failures.append(now)
                return self._page(row["id"], client["name"], host, "合言葉が違います。", 403)
            self._failures.clear()
            db.execute("DELETE FROM requests WHERE id=?", (row["id"],))
            code = secrets.token_urlsafe(32)
            db.execute("INSERT INTO codes VALUES (?,?,?,?,?)",
                       (_sha(code), row["client_id"], row["redirect_uri"], row["challenge"], now + CODE_TTL))
        return RedirectResponse(self._back(row["redirect_uri"], code=code, state=row["state"]), status_code=302,
                                headers=_NO_STORE)

    # --- token -------------------------------------------------------------
    def _issue(self, db: sqlite3.Connection, client_id: str, family: str) -> Response:
        now = time.time()
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        db.execute("INSERT INTO tokens VALUES (?,?,?,?,?,?,0)",
                   (family, client_id, _sha(access), now + ACCESS_TTL, _sha(refresh), now + REFRESH_TTL))
        return JSONResponse({"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL,
                             "refresh_token": refresh, "scope": "mcp"}, headers=_NO_STORE)

    async def token(self, request: Request) -> Response:
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8", "replace")).items()}
        grant = form.get("grant_type")
        now = time.time()
        with self._lock, self._conn() as db:
            db.execute("DELETE FROM codes WHERE expires<?", (now,))
            db.execute("DELETE FROM tokens WHERE refresh_exp<?", (now,))
            if grant == "authorization_code":
                row = db.execute("SELECT * FROM codes WHERE hash=?", (_sha(form.get("code", "")),)).fetchone()
                if row is not None:
                    db.execute("DELETE FROM codes WHERE hash=?", (row["hash"],))  # single use, even if the checks below fail
                verifier = form.get("code_verifier", "")
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
                if (row is None or form.get("client_id") != row["client_id"]
                        or form.get("redirect_uri") != row["redirect_uri"]
                        or not 43 <= len(verifier) <= 128
                        or not hmac.compare_digest(challenge, row["challenge"])):
                    return _err("invalid_grant", "code is invalid, used or expired")
                return self._issue(db, row["client_id"], secrets.token_urlsafe(12))
            if grant == "refresh_token":
                row = db.execute("SELECT * FROM tokens WHERE refresh_hash=?", (_sha(form.get("refresh_token", "")),)).fetchone()
                if row is None or form.get("client_id") != row["client_id"]:
                    return _err("invalid_grant", "refresh token is invalid or expired")
                if row["refresh_used"]:  # replay: the family is compromised
                    db.execute("DELETE FROM tokens WHERE family=?", (row["family"],))
                    return _err("invalid_grant", "refresh token was already used")
                db.execute("UPDATE tokens SET refresh_used=1 WHERE access_hash=?", (row["access_hash"],))
                return self._issue(db, row["client_id"], row["family"])
        return _err("unsupported_grant_type")
