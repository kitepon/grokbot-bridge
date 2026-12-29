# Idle reply watch: function, data flow and state

Scope: how often the reply watcher in `src/call_bridge/local.py` polls calls that stay open but are not used.
Delivery rules, the bridge API and [held replies](held-reply.md) are unchanged.

## Why: measured before this contract (2026-12-29 23:34 JST)
- forwarder-mac: about 6 GET /poll per second (1,111 polls of 117 calls in 3 min at the bridge, all hosts together).
- MacBook `local.sqlite`: 111 active subscriptions. At the bridge 108 of them had no activity for 30+ days, 2 for 14-30 days, 1 within a day. None is hung up; nothing closes a call except call_hangup.
- `_watch_claimed` widened 2 s -> 16 s (x1.0-1.5 jitter, about 20 s mean) and stayed there for ever: 111 / 20 s = 5.5/s.
- Two subscriptions in state `unknown` (channel, claude-code) were polled every 5 s: `receiver.run` restarts their watcher on each scan, and `_recover_fetched` polled once each time without spacing.

## Decision
Do not hang up calls: they belong to the seats that opened them, and a hangup would stop later replies. Space the polls of calls nobody has used for a day. Client only; bridge API, auth module and delivery rules are unchanged.

## Function map
| Function | Role in this range |
|---|---|
| `LocalStore` schema | column `subscriptions.used_at REAL`. Migration fills it with the newest `deliveries.at` of the call, else the migration time. |
| `LocalStore.used(session_id)` | sets `used_at = now`. `call_send` as local calls it before the remote send; its failure never stops the send. `add`, `adopt` and `adopt_channel` write the same column, and so does `reserve` when it inserts the row of a reply seen for the first time (not when a `failed` row is retried). |
| `Watchers._watch_claimed` | pause: as today while `now - used_at < 86400 s`; otherwise 300 s x 1.0-1.5. A dormant pause waits in 5 s slices that read only the local row, and ends early when `used_at` (back to 2 s) or `state` changes. The row is read after the replies were handled. A NULL `used_at` (a call opened by an older package after the migration) counts as in use and is filled once. |
| `Watchers._recover_fetched` | the GET of an `unknown` channel call runs only when its time in `Watchers.recover_at` (memory) has come: 5 s, doubling to 300 s. When it is not due the watcher returns at once, so the call lock is free, and receipts and `_recover_emitted` still run on every 5 s scan. `_finished` keeps the entry; it is dropped when the call leaves `unknown`. |

## Data flow
```
call_send (any local MCP process) -> LocalStore.used -> local.sqlite
receiver watcher -> reads own row (state, used_at) -> pause length -> GET /poll through the loopback forwarder -> bridge
reply -> existing _handle path (unchanged) -> LocalStore.used
```

## State x event
| State | Event | Next |
|---|---|---|
| in use (poll every 2-24 s) | 24 h without send or reply | dormant (poll every 300-450 s) |
| dormant | this host sends on the call | in use, polls within 5 s |
| dormant | member replies | delivered at the next poll (at most 450 s; each failed poll adds up to 450 s), then in use |
| dormant | hungup at the bridge | closed at the next poll (existing path) |
| dormant | poll fails (5xx / transport) | stays dormant, next poll after the same pause |
| dormant | asked to yield | releases the call lock within 5 s |
| NULL `used_at` | first pause | in use, time stored |
| either | receiver restart | one poll at once, then by persisted `used_at` |
| unknown (channel) | recovery fails | next attempt after 5, 10, ... 300 s |
| unknown (channel) | recovery succeeds | polls at once, then by `used_at` |
| unknown (channel) | receiver restart | attempt at once, spacing starts again |

## Effect and cost
- Mac: 111 calls -> about 0.3 polls/s (from about 6/s).
- Cost: a member's first reply on a call unused for 24 h arrives up to 7.5 min later than now (now up to 24 s). Replies to something this host just sent are not delayed.
- Cost: recovery of an `unknown` call through the bridge's fetched mark can take up to 300 s (was 5 s).
- After the migration, calls without a recorded delivery time stay in use for 24 h, so the full drop shows a day after each install.
- Limit: a local MCP process still running the old package does not write `used_at` when it sends; the reply to a send on a dormant call can be up to 7.5 min late until that process restarts. Calls it opens are covered by the NULL rule.
- No refusal, lock or stop is added; every wait ends by time.
