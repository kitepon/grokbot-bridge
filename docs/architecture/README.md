# Bridge architecture contracts

The published source keeps scoped function/data-flow contracts here.
Each change updates its contract before implementation.

| Scope | Function and data-flow contract |
| --- | --- |
| Bridge operator -> BellTeam connection settings | [Public connection handoff](connection-handoff.md) |
| Terminal-side token resolution and 401 handling | [Client token](client-token.md) |
| Retry after a certain terminal delivery failure | [Held reply](held-reply.md) |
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
