# MCP OAuth 2.1 beside static Bearer: function, data flow and state

Scope: how a standard OAuth MCP client (Gemini "Connect to MCP Server") gets a `system=local` access token for `/mcp` and `/v0`.
Added 2026-12-03 (Owner instruction via Trony, chart bellteam/bellteam-dev/call-bridge-mcp-oauth-liter).
Unchanged and not drawn here: static Bearer entries (`auth.py` `Authenticator._load_entries`, token file), every `/v0` and MCP tool handler, the courier path.

## Contract (public interface)

Enabled only when `CALL_BRIDGE_OAUTH_ISSUER` (public base URL, e.g. `https://call.kitepon.dev`) is set. Unset = no new route answers, 401 body and headers stay byte-identical to before.

| Route | Auth | Role |
|---|---|---|
| `GET /.well-known/oauth-protected-resource` (and `/mcp` suffix form) | none | RFC 9728 metadata: resource = issuer + `/mcp`, authorization_servers = [issuer] |
| `GET /.well-known/oauth-authorization-server` | none | RFC 8414 metadata: endpoints below, `S256` only, `authorization_code` + `refresh_token`, auth method `none` |
| `POST /register` | none | RFC 7591 DCR: public client, redirect_uris must be https (or loopback http); capped client count |
| `GET/POST /authorize` | Owner gate | Shows the approval page; POST needs the Owner gate to pass; issues a single-use code bound to client, redirect_uri, PKCE challenge |
| `POST /token` | none (public client + PKCE) | `authorization_code` (verifies PKCE) and `refresh_token` (rotating) |
| every other path | Bearer | static entry first (unchanged); else an OAuth access token = `Principal(name="oauth:<client>", system="local")` |

401 from the middleware adds `WWW-Authenticate: Bearer resource_metadata="<issuer>/.well-known/oauth-protected-resource"` only when enabled. A static token never reaches the OAuth store; a wrong header still gets the same 401/403 as before.

## Owner gate

Only the Owner may approve (the authorize URL is public through Cloudflare Tunnel). Owner's choice 2026-12-03 23:47 JST: **Cloudflare Access**. Two gates, either or both configurable; at least one must be set or authorize refuses (never auto-approves):
- Access (chosen): `CALL_BRIDGE_OAUTH_ACCESS_TEAM` (team domain URL), `_AUD` (application AUD tag), `_EMAIL` (Owner's e-mail; a comma list is allowed), all three or the bridge refuses to start. Cloudflare Access protects the path `/authorize` (policy: the Owner's e-mail). The bridge does not trust that rule alone: every GET and POST `/authorize` must carry a `Cf-Access-Jwt-Assertion` that verifies (RS256, team JWKS `<team>/cdn-cgi/access/certs`, issuer = team, audience = AUD, not expired, `email` = Owner). Anything else, including a JWKS fetch failure, is 403 (fails closed), so a dropped Cloudflare rule cannot open the page.
- Passcode (optional, adds a second factor): `CALL_BRIDGE_OAUTH_PASSCODE_HASH` (scrypt). 5 wrong in 15 minutes lock approvals for 15 minutes (self-exit by time, in-process).
The authorize request is stored server-side and the form carries only its id. `/register`, `/token` and the `.well-known` routes stay public by design: they grant nothing without an approved code.

## Data flow

```
Gemini -> POST /mcp (no token)        -> 401 + WWW-Authenticate resource_metadata
       -> GET  /.well-known/oauth-protected-resource -> GET /.well-known/oauth-authorization-server
       -> POST /register              -> client_id (stored)
       -> browser GET /authorize?...  -> pending request id (stored 10 min) -> page
       -> Owner POST /authorize (id + passcode) -> gate ok -> code (stored sha256, 10 min, single use) -> 302 redirect_uri?code&state
       -> POST /token (code + verifier) -> access (1 h) + refresh (30 d), stored as sha256
       -> POST /mcp  Authorization: Bearer <access> -> Principal system=local
       -> POST /token refresh_token   -> new pair, old refresh dead (replay of a used refresh kills the family)
```

State: SQLite `CALL_BRIDGE_OAUTH_DB` (default `data/oauth.db`), tables clients, requests, codes, tokens. Tokens and codes are stored only as sha256. Rows past expiry are deleted when read or issued. No IP or User-Agent is stored.

## Function map

| Function | Role |
|---|---|
| `oauth.OAuth.from_env()` | Reads the env above; returns None when issuer unset |
| `oauth.OAuth.principal(token)` | Access token -> Principal or None |
| `oauth.OAuth.metadata_*`, `register`, `authorize_get`, `authorize_post`, `token` | Route bodies (called by thin `server.py` routes) |
| `server.BearerAuthMiddleware.dispatch` | Skips auth for the OAuth routes when enabled; tries static first, then OAuth; adds the 401 header |

## Tests

`tests/test_oauth.py`: static tokens and 401 unchanged when disabled and when enabled; full code+PKCE flow; wrong verifier, reused code, wrong redirect_uri, wrong passcode, lockout, no gate; Access gate (missing/garbage/other-email/other-app/other-issuer/expired JWT refused, Owner JWT approves, public routes stay public); refresh rotation and replay.
