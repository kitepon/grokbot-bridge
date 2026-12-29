# Bridge architecture contracts

The published source keeps scoped function/data-flow contracts here.
Each change updates its contract before implementation.

| Scope | Function and data-flow contract |
| --- | --- |
| Bridge operator -> BellTeam connection settings | [Public connection handoff](connection-handoff.md) |
| Terminal-side token resolution and 401 handling | [Client token](client-token.md) |
| Retry after a certain terminal delivery failure | [Held reply](held-reply.md) |
| Poll spacing of calls nobody uses | [Idle reply watch](idle-watch.md) |
| Standard MCP OAuth 2.1 beside static Bearer (Gemini) | [MCP OAuth](mcp-oauth.md) |

The connection handoff contract includes the unchanged authentication,
public server and BellTeam UNIX caller connections in its scope. It adds
an operator CLI only; server/local/courier delivery ownership is unchanged.
The broader function-map refactor remains an unpublished separate branch;
its diagrams do not describe this published implementation.

## call_poll long-poll contract

`call_poll(session_id, party, after_seq=0, wait_sec=0)` is an async MCP tool. `wait_sec` is clamped to 0..25.
With `wait_sec=0` it behaves as a single mark-delivered poll. With `wait_sec>0` and no messages after `after_seq`,
it peeks (no delivered mark) about once a second until a message arrives, the session is no longer `ringing`/`open`
(hangup/ended), or the deadline passes. It then does one normal mark-delivered poll and returns it (`messages: []` on timeout).
Errors (`forbidden`, `not_found`, `rejected`) return immediately. `db.poll_messages` semantics are unchanged.

## Tool annotations

`server.py` sets MCP `ToolAnnotations` on its 9 tools so clients can skip approval on reads.
Only these three hints are set; `title` and `openWorldHint` stay unset. Pinned by `tests/test_tool_annotations.py`.

| Tool | readOnlyHint | destructiveHint | idempotentHint |
| --- | --- | --- | --- |
| call_directory, call_list, call_info, call_history | true | false | true |
| call_poll | true | false | true |
| call_open, call_send, call_receipt | false | false | false |
| call_hangup | false | false | true |

`call_poll` is marked read-only: its only writes are the caller's own read marks
(`delivered_to_*`, the local side's `local_seen_at`, and `ringing`→`open` on the member's first read).
The local gateway (`local.py`, `grokbot-bridge-local`) serves its own separate tool list and is not annotated here.

## call_send implicit open contract (B5)

Entry port: `call_send(session_id=None, from_party="local", message="", reply_required=True, sender_name=None, sender_team=None, member_name=None, member_system="grokbot", local_id=None, local_label=None, local_system=None, purpose=None)` in `server.py`.

Data flow and state transitions:
- **Existing session (`session_id` provided and non-blank)**: unchanged path (`_party_denied` → `resolve_sender` for `local` → `dispatch_send`).
- **Implicit open (`session_id` omitted or blank)**:
  1. Reject `from_party != "local"`, blank `message`, or blank `member_name` (`error="rejected"`, no session created).
  2. Resolve `local_system = local_system or principal.system or "local"` and `local_id = local_id or principal.id or (principal.name if principal.system == "local" else "")` (reject if empty).
  3. Validate sender via `resolve_sender` (preserving legacy ID-less bound-token fallback via `principal.name` / `member_display_name`) **before** creating any session row so rejected/forbidden callers never leave orphan `ringing` rows.
  4. Default `local_label` to the resolved `sender_name` when omitted.
  5. Call `_open(principal, local_id, local_label, member_name, purpose, member_system, local_system)` — runs the exact same `member_system`/`local_system` validation, `check_open`, `resolve_bellteam_member` / `resolve_member_agent_id`, and `CallStore.open_session(...)` (`status="ringing"`). Any open error returns immediately with no session row created.
  6. Call `dispatch_send(store, opened["session_id"], "local", message, reply_required, sender_name, sender_team)` — runs the exact same sender preface, `ringing`→`open` transition, `grokbot_outbox` / BellTeam delivery, and receipt contracts.
  7. Return the `dispatch_send` result with `session_id` (plus `member_name`, `member_system`, `member_id` from the opened session; on delivery error, still include `session_id` of the opened session).
- **State owner**: `CallStore` (`calls.db`) remains the sole owner of sessions, messages, outbox rows, and receipts.
- **Guidance**: `_INSTRUCTIONS` and tool descriptions direct callers to call `call_send` directly with `member_name` (omitting `session_id`) when the recipient is known, and to call `call_directory(query=...)` only when the recipient name/id is unknown.
- **Boundary**: `local.py` (`grokbot-bridge-local`) is unchanged (`call_open` continues to register local parent-delivery subscriptions).
