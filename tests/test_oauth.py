"""MCP OAuth beside static Bearer (docs/architecture/mcp-oauth.md)."""

from __future__ import annotations

import base64
import hashlib
import importlib
import json
import os
import tempfile
from unittest import mock
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from call_bridge import oauth

ISSUER = "https://call.example.test"
STATIC = "static-secret-token"
PASSCODE = "owner-passcode"
REDIRECT = "https://gemini.example.test/cb"
TEAM = "https://team.cloudflareaccess.test"
AUD = "aud-tag-1"
OWNER = "owner@example.test"


def _load(tmp: str, *, enabled: bool, passcode: bool = True, access: bool = False):
    tokens = os.path.join(tmp, "tokens.json")
    with open(tokens, "w") as fh:
        json.dump({"tokens": [{"name": "mac", "sha256": hashlib.sha256(STATIC.encode()).hexdigest(), "system": "local"}]}, fh)
    env = {"CALL_BRIDGE_TOKENS_FILE": tokens, "CALL_BRIDGE_DB": os.path.join(tmp, "calls.db"), "CALL_BRIDGE_TOKEN": ""}
    if enabled:
        env["CALL_BRIDGE_OAUTH_ISSUER"] = ISSUER
        env["CALL_BRIDGE_OAUTH_DB"] = os.path.join(tmp, "oauth.db")
        if passcode:
            env["CALL_BRIDGE_OAUTH_PASSCODE_HASH"] = oauth.hash_passcode(PASSCODE)
    if access:
        env.update({"CALL_BRIDGE_OAUTH_ACCESS_TEAM": TEAM, "CALL_BRIDGE_OAUTH_ACCESS_AUD": AUD,
                    "CALL_BRIDGE_OAUTH_ACCESS_EMAIL": OWNER})
    with mock.patch.dict(os.environ, env, clear=False):
        os.environ.pop("CALL_BRIDGE_OAUTH_ISSUER", None) if not enabled else None
        from call_bridge import server
        server = importlib.reload(server)
        app = server.mcp.streamable_http_app()
        app.add_middleware(server.BearerAuthMiddleware)
        return server, TestClient(app, follow_redirects=False)


@pytest.fixture()
def off():
    with tempfile.TemporaryDirectory() as tmp:
        yield _load(tmp, enabled=False)


@pytest.fixture()
def on():
    with tempfile.TemporaryDirectory() as tmp:
        yield _load(tmp, enabled=True)


def _pkce():
    verifier = base64.urlsafe_b64encode(os.urandom(40)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _register(client):
    r = client.post("/register", json={"client_name": "Gemini", "redirect_uris": [REDIRECT]})
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def _approve(client, client_id, challenge, passcode=PASSCODE):
    page = client.get("/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
                                            "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz"})
    assert page.status_code == 200
    rid = page.text.split("name=request_id value='")[1].split("'")[0]
    return client.post("/authorize", content=f"request_id={rid}&passcode={passcode}",
                       headers={"content-type": "application/x-www-form-urlencoded"})


def _tokens(client, client_id, code, verifier):
    return client.post("/token", content=f"grant_type=authorization_code&code={code}&client_id={client_id}"
                       f"&redirect_uri={REDIRECT}&code_verifier={verifier}",
                       headers={"content-type": "application/x-www-form-urlencoded"})


def _flow(client):
    cid = _register(client)
    verifier, challenge = _pkce()
    done = _approve(client, cid, challenge)
    assert done.status_code == 302, done.text
    q = parse_qs(urlparse(done.headers["location"]).query)
    assert q["state"] == ["xyz"] and q["iss"] == [ISSUER]
    return cid, verifier, q["code"][0]


def test_disabled_changes_nothing(off):
    server, client = off
    assert server.OAUTH is None
    r = client.get("/v0/sessions/none/history", headers={"authorization": f"Bearer {STATIC}"})
    assert r.status_code != 401
    r = client.post("/mcp", json={})
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    assert client.get("/.well-known/oauth-authorization-server").status_code == 401


def test_static_token_unchanged_when_enabled_and_401_advertises_metadata(on):
    server, client = on
    r = client.get("/v0/sessions/none/history", headers={"authorization": f"Bearer {STATIC}"})
    assert r.status_code != 401
    r = client.get("/v0/sessions/none/history", headers={"authorization": "Bearer wrong"})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == f'Bearer resource_metadata="{ISSUER}/.well-known/oauth-protected-resource"'
    meta = client.get("/.well-known/oauth-protected-resource").json()
    assert meta["resource"] == f"{ISSUER}/mcp" and meta["authorization_servers"] == [ISSUER]
    asm = client.get("/.well-known/oauth-authorization-server").json()
    assert asm["code_challenge_methods_supported"] == ["S256"] and asm["token_endpoint"] == f"{ISSUER}/token"


def test_full_flow_gives_system_local_and_refresh_rotates(on):
    server, client = on
    cid, verifier, code = _flow(client)
    t = _tokens(client, cid, code, verifier)
    assert t.status_code == 200, t.text
    body = t.json()
    p = server.OAUTH.principal(body["access_token"])
    assert p is not None and p.system == "local" and not p.ops and p.id is None
    assert client.get("/v0/sessions/none/history", headers={"authorization": f"Bearer {body['access_token']}"}).status_code != 401
    again = _tokens(client, cid, code, verifier)  # code is single use
    assert again.status_code == 400
    refresh = f"grant_type=refresh_token&client_id={cid}&refresh_token="
    h = {"content-type": "application/x-www-form-urlencoded"}
    r2 = client.post("/token", content=refresh + body["refresh_token"], headers=h)
    assert r2.status_code == 200 and r2.json()["access_token"] != body["access_token"]
    replay = client.post("/token", content=refresh + body["refresh_token"], headers=h)  # old refresh reused
    assert replay.status_code == 400
    assert server.OAUTH.principal(r2.json()["access_token"]) is None  # whole family killed


def test_pkce_redirect_and_client_checks(on):
    server, client = on
    cid, verifier, code = _flow(client)
    assert _tokens(client, cid, code, "x" * 50).status_code == 400  # wrong verifier burns the code
    assert _tokens(client, cid, code, verifier).status_code == 400
    r = client.get("/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": "https://evil.test/cb",
                                         "code_challenge": "c", "code_challenge_method": "S256"})
    assert r.status_code == 400  # no redirect to an unregistered uri
    r = client.get("/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT,
                                         "code_challenge": "c", "code_challenge_method": "plain"})
    assert r.status_code == 302 and "error=invalid_request" in r.headers["location"]
    assert client.post("/register", json={"redirect_uris": ["http://evil.test/cb"]}).status_code == 400


def test_owner_gate_wrong_passcode_lockout_and_no_gate(on):
    server, client = on
    cid = _register(client)
    _, challenge = _pkce()
    for _ in range(oauth.LOCK_AFTER):
        assert _approve(client, cid, challenge, "wrong").status_code == 403
    assert _approve(client, cid, challenge, PASSCODE).status_code == 429  # even the right one waits
    server.OAUTH._failures.clear()
    assert _approve(client, cid, challenge, PASSCODE).status_code == 302


def test_without_a_configured_gate_nobody_is_approved():
    with tempfile.TemporaryDirectory() as tmp:
        server, client = _load(tmp, enabled=True, passcode=False)
        cid = _register(client)
        _, challenge = _pkce()
        r = _approve(client, cid, challenge, "anything")
        assert r.status_code == 403 and "location" not in r.headers


# --- Cloudflare Access gate -------------------------------------------------
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
import jwt as pyjwt  # noqa: E402
import time as _time  # noqa: E402

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _Jwks:
    def get_signing_key_from_jwt(self, _token):
        return mock.Mock(key=_KEY.public_key())


def _access_jwt(email=OWNER, aud=AUD, iss=TEAM, exp_in=300):
    return pyjwt.encode({"email": email, "aud": aud, "iss": iss, "exp": int(_time.time()) + exp_in}, _KEY, algorithm="RS256")


@pytest.fixture()
def gated():
    with tempfile.TemporaryDirectory() as tmp:
        server, client = _load(tmp, enabled=True, passcode=False, access=True)
        server.OAUTH._jwks = _Jwks()
        yield server, client


def _get_authorize(client, cid, challenge, headers):
    return client.get("/authorize", headers=headers, params={
        "response_type": "code", "client_id": cid, "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz"})


def test_access_gate_refuses_everything_but_the_owners_valid_jwt(gated):
    server, client = gated
    cid = _register(client)
    _, challenge = _pkce()
    bad = {
        "none": {},
        "garbage": {"cf-access-jwt-assertion": "not-a-jwt"},
        "other email": {"cf-access-jwt-assertion": _access_jwt(email="other@example.test")},
        "other app": {"cf-access-jwt-assertion": _access_jwt(aud="another")},
        "other issuer": {"cf-access-jwt-assertion": _access_jwt(iss="https://evil.test")},
        "expired": {"cf-access-jwt-assertion": _access_jwt(exp_in=-10)},
    }
    for name, headers in bad.items():
        assert _get_authorize(client, cid, challenge, headers).status_code == 403, name
        assert client.post("/authorize", headers=headers, content="request_id=x").status_code == 403, name


def test_access_gate_owner_approves_without_a_passcode_and_flow_completes(gated):
    server, client = gated
    cid = _register(client)
    verifier, challenge = _pkce()
    h = {"cf-access-jwt-assertion": _access_jwt()}
    page = _get_authorize(client, cid, challenge, h)
    assert page.status_code == 200 and "passcode" not in page.text
    rid = page.text.split("name=request_id value='")[1].split("'")[0]
    done = client.post("/authorize", headers={**h, "content-type": "application/x-www-form-urlencoded"}, content=f"request_id={rid}")
    assert done.status_code == 302
    code = parse_qs(urlparse(done.headers["location"]).query)["code"][0]
    assert _tokens(client, cid, code, verifier).status_code == 200


def test_access_gate_is_unset_when_only_part_is_configured():
    with pytest.raises(ValueError):
        oauth.OAuth(ISSUER, ":memory:", access_team=TEAM)


def test_public_oauth_endpoints_do_not_need_access(gated):
    _, client = gated
    assert client.get("/.well-known/oauth-authorization-server").status_code == 200
    assert client.post("/register", json={"redirect_uris": [REDIRECT]}).status_code == 201
