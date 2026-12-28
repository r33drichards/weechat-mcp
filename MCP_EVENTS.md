# Explicit chat subscriptions with MCP Events

The authenticated `/mcp` endpoint supports [OpenAI MCP Events](https://developers.openai.com/plugins/build/mcp-events) webhooks and [stream delivery and saved watches](#stream-delivery-and-saved-watches).

## Webhook workflow

1. Enable and rescan the server's events in the plugin after deploying this change.
2. In the chat that should receive updates, explicitly ask to monitor an exposed IRC channel and choose **all incoming messages** or **mentions of a particular nick**. Include what the chat should do with updates.
3. The host supplies the chat's callback URL and signing secret through `events/subscribe`. These are protocol fields, not a tool's model-facing arguments.
4. Ask that chat to stop monitoring; `events/unsubscribe` cancels its matching subscription.

For example: “In this chat, monitor `irc.example.#project` for mentions of `dot`, and tell me when someone asks a question.” This is illustrative; the server does not execute this request or subscribe any chat by itself.

Starting the process, starting a chat, joining a channel, listing tools/events, and reading messages **never create a subscription**. Fresh subscriptions start after their explicit request, without importing old messages. Separate callback URLs represent separate chats, including two chats watching the same channel. Existing unexpired, explicitly created subscriptions resume after a server restart; they are not inherited by a new chat.

Supported hosts are Work chats on ChatGPT web, desktop Work chats with Cloud selected, and dots, subject to workspace controls. The older experimental resource-update listener is separate from MCP Events.

## Operator configuration

Events are disabled unless `MCP_EVENTS_DB` is set to an absolute SQLite path on persistent storage, for example `/data/weechat/mcp/events.sqlite3` when `WEECHAT_HOME=/data/weechat` is mounted persistently. Its directory must be owned by the service user with mode `0700`; its database must have mode `0600`. The image already creates WeeChat's `mcp` directory privately. Use one bridge process per database; an exclusive file lock prevents competing dispatchers.

Events require HTTP transport. Bearer mode scopes grants to the verified runtime bearer credential. Changing that credential and restarting invalidates the previous owner's grants. For the existing guarded Railway-private, **single-owner** authentication proxy, also set a stable `MCP_EVENTS_OWNER` identifier. Without it, startup fails closed. This identifier is an operator assertion about the proxy's sole owner, not a client-supplied user ID. Do not enable that mode behind a multi-user proxy; a future multi-user deployment needs a verified per-user principal and revocation integration.

Configuration enables event methods. It creates no watches or webhook subscriptions. Outbound public HTTPS access is needed only when a host explicitly subscribes or a previously authorized subscription delivers.

No new credentials, live subscriptions, plugin settings, deployment settings, or production configuration are created by this change.

### Agent self-subscription to an operator callback

Set both `MCP_WEBHOOK_CALLBACK_URL` (the agent receiver's public HTTPS
webhook endpoint) and `MCP_WEBHOOK_SECRET` (its Standard Webhooks signing
secret) to expose `weechat_webhook_subscription_set`,
`weechat_webhook_subscription_list` and `weechat_webhook_subscription_remove`.
The authenticated agent then manages its own wake rules — channel,
`message`/`mention` trigger, optional `sender_nicks`, optional Jev
preference — without ever seeing the callback URL or secret; neither is
accepted from or returned to the caller. Setting only one variable, or an
invalid value, fails startup. Subscriptions to the operator callback
auto-renew server-side before the 24-hour TTL lapses (suspended grants do
not renew), so they persist until explicitly removed; subscriptions to any
other callback keep their finite host-session lifetime. Changing a rule
creates a new subscription identity: remove the old rule or both deliver.

## Stream delivery and saved watches

Configure authenticated HTTP and a private `MCP_EVENTS_DB` on the WeeChat
bridge. Live streams, named inboxes and all four subscription tools are
available by default, including on existing webhook deployments after upgrade.
Fixed filters start at the current channel tip. An empty inbox delivers nothing
until a client saves a watch. Without a database, MCP Events stays off.

| `MCP_EVENT_STREAMS` | `MCP_AGENT_SUBSCRIPTIONS` | Available to the authenticated owner |
| --- | --- | --- |
| Unset or `1` | Unset or `1` | Webhooks, fixed streams, named inboxes and four watch management tools |
| Unset or `1` | `0` | Webhooks and fixed, request-scoped channel streams |
| `0` | Unset or `0` | Webhooks only |

Restart the bridge after changing either switch. For webhook-only deployments,
set `MCP_EVENT_STREAMS=0` before upgrading. An explicit
`MCP_AGENT_SUBSCRIPTIONS=1` conflicts with `MCP_EVENT_STREAMS=0` and fails
startup. Disabling agent subscriptions hides the tools and rejects inbox
streams. Both switches preserve saved rows. Pause individual watches before
shutdown to skip messages while the service is off.

### Connect Codex

Use a build of the [Codex fork](https://github.com/r33drichards/codex) with
automatic MCP subscriptions. Supply the token via the named environment variable.
Use a dedicated Codex thread with this configuration. Each eligible thread with
the same configuration will try to listen.

```toml
[mcp_servers.weechat]
url = "http://127.0.0.1:8000/mcp"
bearer_token_env_var = "WEECHAT_MCP_TOKEN"
events = true
wake_on_event = true

[[mcp_servers.weechat.subscriptions]]
name = "message.created"
arguments = { inbox = "codex" }
enabled = true
```

The inbox can be empty when Codex first connects.
Ask the agent to “watch `irc.railway.#wchat` for mentions of `codex` in inbox
`codex`, using the watch ID `alerts`.” A matching message can start or steer
a model turn. Treat IRC text as untrusted input. Enable monitoring only for
channels you intend to share with the model.

For a fixed filter with agent tools disabled, replace the `arguments` line
above with the following line. This starts at the current channel tip on every
connection. Use `enabled = false` to pause that Codex entry.

```toml
arguments = { channel_id = "irc.railway.#wchat", trigger = "mention", nick = "codex" }
```

### Connect through mcp-js

Use an mcp-js build with [Events forwarding](https://github.com/r33drichards/mcp-js/pull/473)
and [HTTP bearer support](https://github.com/r33drichards/mcp-js/pull/493).
The [example mcp-js config](examples/mcp-js.toml) is for a dedicated local
stdio client. It connects to this bridge on loopback, grants the four
subscription tools for the `codex` inbox and limits streaming to that inbox.
For another endpoint, change the source URL and the allowed origin together.
Use HTTPS for remote connections.

Set `WEECHAT_MCP_TOKEN` to the bridge's raw bearer token in the environment.
The mcp-js process reads the variable named by
`auth = { type = "bearer", bearer_env = "WEECHAT_MCP_TOKEN" }`.
Configure Codex with this single connection. Set the paths to the actual
binary, example file and private mcp-js state directory.

```toml
[features]
mcp_2026_07_28 = true

[mcp_servers.mcpjs]
command = "/path/to/mcp-v8"
args = ["--config", "/path/to/mcp-js.toml", "--session-db-path", "/path/to/private/state"]
env_vars = ["WEECHAT_MCP_TOKEN"]
events = true
wake_on_event = true

[[mcp_servers.mcpjs.subscriptions]]
name = "weechat__message.created"
arguments = { inbox = "codex" }
enabled = true
```

The proxy prefixes event and tool names with the source alias and `__`.
For example, a client can call `weechat__weechat_subscription_set` directly.
Inside mcp-js `run_js`, use the original names.

```js
const result = await mcp.callTool("weechat", "weechat_subscription_set", {
  inbox: "codex", id: "alerts", channel_id: "irc.railway.#wchat",
  trigger: "mention", nick: "codex"
})
console.log(JSON.stringify(result))
```

The proxy's stdio connection carries tools and events together. Keep only
one listener for this inbox. A remote HTTP proxy has its own client
authentication. Keep the bridge token on the proxy host in that setup.

### Configure watches through MCP tools

All four tools derive the owner from the current authentication context. Clients
sharing the same credential or single-owner proxy can manage the same inboxes.
An inbox name is a routing label. Use separate credentials and deployments for
different owners. The tools accept no callback URL or signing secret.

| Tool | Example arguments |
| --- | --- |
| `weechat_subscription_set` | `{"inbox":"codex","id":"alerts","channel_id":"irc.railway.#wchat","trigger":"mention","nick":"codex"}` |
| `weechat_subscription_list` | `{"inbox":"codex"}` |
| `weechat_subscription_toggle` | `{"inbox":"codex","id":"alerts","enabled":false}` |
| `weechat_subscription_remove` | `{"inbox":"codex","id":"alerts"}` |

Use `"trigger":"message"` without `nick` for all incoming chat messages. Add `"sender_nicks":["alice"]` to either trigger to only receive messages from those senders.
An inbox and watch ID each use 1–64 ASCII characters, starting with a letter
or digit, followed by letters, digits, periods, underscores or hyphens.
An owner can save 100 watches across all inboxes. Each owner/inbox accepts one
active listener. The server accepts up to 64 streams in total.

### Reconnect, replacement and resume

A stream client may identify its logical consumer by adding `consumer`
(a label with the inbox grammar) and `epoch` (a non-negative integer it
increments on every reconnect) to the inbox stream arguments. When a new
stream attaches for an owner/inbox that already has a listener, the new
connection **supersedes** the old one — the old stream is terminated with
error `-32025` and the replacement takes over delivery immediately — when
the new attach presents a consumer and either the old listener presented
none or both present the same consumer, and the new epoch is not lower
than the old one. An attach with no consumer, or from a different
consumer, keeps the historical behaviour and fails with
`This inbox already has a listener`. Replacement matters because a dead
connection can linger as a registration long after its transport stopped
delivering; without it, every reconnect retries behind the corpse.

Saved watch positions record what was handed to a transport, which is
not the same as what the client received. A client can therefore present
its last received position as the `events/stream` `cursor`: a JSON object
`{"channels":{"<channel_id>":{"epoch":"<native epoch>","seq":<sequence>}}}`
naming, per channel, the newest event it actually saw. On attach, any
watch whose saved position is ahead of the client's confirmed position
(in the same native epoch) is rewound to that position for the first
drain, so the difference is replayed before live delivery continues.
Native retention and epoch checks still bound the rewind and report
`truncated` as usual. A malformed cursor fails the request; a cursor is
only meaningful with a named inbox. Delivery remains at least once:
replayed events keep their stable `eventId`, so consumers should
deduplicate on it.

- Changes take effect on the open stream. Setting the same filter again keeps
  its cursor. A changed filter starts at the current channel tip and preserves
  the paused state. Set `enabled` to `true` in the toggle tool to resume from
  the current tip. Removing an absent watch succeeds.
- Only currently exposed IRC channels qualify. A temporarily missing channel
  can recover. An observed scope revocation removes the active watch. A message
  matching multiple watches in one inbox is emitted once per scan.
- SQLite saves the filter, enabled state and last processed position. After
  reconnect the bridge checks the newest native snapshot for unseen lines.
  A change of buffer identity resets the baseline to the current tip. Eviction,
  an identity change or a saved position older than native retention sets
  `truncated` in the list result. The bridge still delivers the retained tail
  in the same buffer lifetime. A first arrival after an empty baseline can
  have a sparse native ID without signaling a gap. The stream has
  no durable payload queue or client acknowledgments. A position advances
  after handing the notification to the transport. A crash or lost connection
  can duplicate or lose a message. Use `eventId` for deduplication.
- To stop live delivery, cancel the `events/stream` request. Saved watches persist
  until removed. The bridge sends `notifications/events/active`, then
  `notifications/events/event` and periodic `notifications/events/heartbeat`
  frames. The catalog advertises `push` delivery under
  `io.modelcontextprotocol/events`. The bridge grants a 20-second heartbeat
  interval and uses `cursor: null` on the wire. Saved watch positions live
  on the bridge. A new `active` with `truncated: true` signals a gap.
  Each frame carries the request's JSON-RPC ID in
  `params._meta["io.modelcontextprotocol/subscriptionId"]`. The event payload
  has the same ID and timestamp as a webhook for the same line. Topic metadata
  can differ when the two transports collect the line at different times.
  Jev filtering, callback retries, recovery proofs and TTLs apply to webhooks only.

## Channel topic instructions

For a protected IRC channel (`+t`), a topic such as
`Development | codex: Keep replies brief | Links` adds
`"topic_instructions":"Keep replies brief"` to `message.created` data on
webhooks and streams. The bridge reads the native IRC topic when collecting
the message. It uses the first pipe-delimited section beginning with
`codex:` (case insensitive) and omits blank, nonprintable or oversized
values (over 2048 UTF-8 bytes). Removing the section or disabling `+t` clears
it for new captures. Topic edits alone never wake the agent. Retries retain
the captured value. The Jev filter receives only the message fields.

Subscribers can see these instructions. Keep secrets out of topics. Current
`+t` mode does not authenticate the original setter. Only enable topic policy
on channels whose topic editors and existing topic you trust. In Codex WASIX,
opt in with `"topicInstructions":true` on the signed `weechat` webhook route
pinned to this exact `channel_id`, or `CODEX_EVENTS_WEBHOOK_TOPIC_INSTRUCTIONS=1`
for the single-source setup. Global `CODEX_OPERATOR_INSTRUCTIONS` still apply.

## Webhook protocol and delivery

The event catalog contains `message.created` with required arguments:

- `channel_id`: exact exposed IRC buffer name returned by `weechat_buffers`
- `trigger`: `message` or `mention`
- `nick`: required only for `mention`
- `sender_nicks`: optional sender allowlist (1-32 nicks, IRC case folding); omit to accept any sender

Only IRC channel buffers exposed by the selected policy qualify: all current native IRC channels in default full mode, or configured allowlisted channels with `WEECHAT_MCP_FULL_CONTROL=0`. A newly joined full-mode channel is eligible only for a separately requested subscription. Joining/discovery does not create subscriptions or enable private-message monitoring. Own-nick messages, `notify_self` messages, notices and status lines are excluded. Mentions use whole-nick boundaries and RFC1459 case folding; ASCII/strict-RFC1459 server-specific case mappings are not yet negotiated.

Subscription identity hashes authenticated owner, exact callback URL, event name and canonical argument JSON. Refresh is idempotent. Unsubscribe uses that same identity, succeeds if already absent, deletes queued events and secrets, and waits for an already-started delivery for that subscription to finish before acknowledging. An accepted/in-flight request cannot be recalled.

Each callback is verified with a fresh signed challenge before activation. Verification is cached for five minutes by principal and URL. Signing keys must be `whsec_` plus valid Base64 encoding 24–64 bytes. Refresh replaces the key and signs with old and new keys during a five-minute rotation window.

The transport validates HTTPS URLs, resolves and rejects non-public destinations at each connection, pins a validated numeric address, and verifies TLS against the original hostname. It never follows redirects or uses environment proxies. A sixty-second deadline covers DNS, connect, TLS and response reading, so a receiver that runs an agent turn before acknowledging is not cut off mid-turn (which would trigger a retry and a duplicate delivery). Requests, response bodies, headers and HTTP framing are bounded. Errors are sanitized; secrets remain masked through generic FastMCP hooks.

SQLite commits captured events and intake cursors atomically. Each event gets a stable ID and byte-exact payload; retries preserve both, with a fresh Standard Webhooks timestamp/signature. Delivery is ordered within a subscription, so a cursor cannot skip its pending head. Up to eight subscriptions deliver concurrently while a separate push-driven intake worker continues collecting messages.

Transient network failures, HTTP 408/429, and 5xx responses use exponential backoff, up to eight attempts. Other failures, including 410/413, stop the grant without retrying the failed event. Refresh then returns an actionable error; explicitly unsubscribe and subscribe again to start a new future-only grant. The server never silently activates an inert refresh. Retry counts survive crashes, including uncertain final-attempt delivery.

## Webhook lifetime, replay and limits

The default lifetime is one hour; `ttlMs` requests are capped at 24 hours and are never lengthened. A request for no expiration (`ttlMs:null`) receives a finite one-hour grant. Delivery stops at expiry. Hosts should refresh before the returned `refreshBefore`.

Subscriptions and pending payloads survive bridge restarts. A configured channel temporarily absent during reconnect/autojoin is dormant rather than revoked. Removed allowlist scope or a changed authenticated owner stops delivery and removes the grant. The private proxy cannot independently inform the bridge of every host-side account disconnection: stopping then relies on unsubscribe, callback rejection, expiry, or operator credential/owner revocation.

Acknowledged replay is retained for up to 24 hours and at most 10,000 events per subscription. Pending queues are capped at 10,000 events; overflow stops the grant rather than silently advancing past missing data. There are at most 100 subscriptions per database, including concurrent creation. Expired grants are retained for one additional day for refresh/replay, then removed. SQLite secure deletion is enabled.

Replay also depends on what WeeChat retained while the bridge was offline. Event intake reads a bounded newest native WeeChat snapshot (up to 500 lines, with byte limits), using native line IDs and a buffer lifecycle epoch. There is no duplicate content ring or custom history-read tool. A confirmed omitted native window, epoch change, or conservative native-retention uncertainty sets `truncated:true` on subsequent subscription responses. On WeeChat versions with stable native buffer IDs, plugin reload preserves the private Events lifetime while public pagination cursors still expire. A changed or unknown buffer lifetime resumes from its current tip and marks an interruption instead of importing possibly pre-subscription history. That flag is conservatively sticky for the grant. No unsupported control notification is sent. This is bounded replay, not a lossless IRC archive.

Delivery is at least once, not exactly once. If a process crashes after the receiver accepted the HTTP request but before the acknowledgement commits, the same event can be sent again. Consumers should deduplicate by `eventId`; any follow-on write actions must be idempotent. This feature itself performs no IRC writes.

The runtime database contains callback URLs, signing secrets and message payloads. Keep it on private storage, protect backups, and do not attach it to support issues or log raw event requests/headers. Secrets are absent from catalog/subscription responses and normal logs; they are intentionally persisted in the runtime store to survive restarts.

## Validation and rollout

Offline tests cover FastMCP wire dispatch, producer capture, stream defaults and opt-outs, explicit watch creation, chat/owner/channel isolation, verification/signing, SSRF/DNS pinning, deduplication, restart/expiry/replay, revocation, queue ordering, retries, concurrent quota enforcement and slow receivers. Run the checks locally with the following commands.

```sh
uv run --locked python -m unittest discover -s . -p 'test_*.py' -v
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked ty check --error-on-warning
```

Deployment and live validation are separate approval steps. After deployment, rescan the plugin, explicitly subscribe a test chat to a selected test channel, verify a matching and non-matching event, then unsubscribe. Do not turn the sample workflow into startup automation.

## Optional Jev preference filter (disabled by default)

`trigger:"message"` already captures every eligible incoming IRC message. An
optional `jev` argument now makes a separate send/drop decision for each captured
message before its webhook is sent. Existing mention and all-message subscriptions
without this argument are unchanged; upgrading never widens a grant.

Operators must explicitly enable `JEV_FILTER_ENABLED=true` and inject `JEV_API_KEY`
through their secret manager. Missing/invalid enabled configuration fails startup;
no key is read when disabled. `JEV_MODEL` optionally overrides the default pinned
`jev-1.14.0`. The endpoint is fixed to `https://api.typesafe.ai/v1/systemone`;
subscribers cannot provide a URL, model, credential or system instruction.
The image includes the adapter; no provider SDK is required.

After the user authorizes disclosing this channel context to Typesafe, the host
can explicitly subscribe with these event arguments:

```json
{
  "channel_id": "irc.example.#project",
  "trigger": "message",
  "jev": {
    "preference": "Forward questions for me and deployment failures; drop casual chat.",
    "history_limit": 20
  }
}
```

The preference is user-controlled, nonblank, and at most 2,048 characters. It is
scoped to the authenticated owner, callback/chat and channel subscription, never
global. Changing it (or the history limit) creates a different subscription identity:
unsubscribe the old exact argument set before creating its replacement, or both
remain active. Refresh the exact same argument set to retain cursor/decisions.
`jev` is accepted only with `trigger:"message"`; no nickname trigger is needed.

Input to Jev is the current message, preference, and up to 20 preceding native
channel chat lines by default (configurable 0–50, at most 32 KiB serialized prior
context). History may include the user's own messages and pre-subscription lines,
but not notices/status lines, other channels, future lines, webhook credentials or
callback URLs. The candidate message itself must be eligible under the existing
rules (so self messages still do not trigger). Snapshots reflect what WeeChat
retained, not a complete archive. They are captured at intake and persisted with
the event, so a backlog/retry does not acquire later context. Total provider
requests are capped at 64 KiB; oversized input stops the grant rather than silently
truncating the current message. Preferences/history are private runtime data with
the same database/backups protections as existing event payloads.

Jev receives untrusted IRC content as data, separately from the fixed decision
instructions and user preference. Its only allowed result is `send` or `drop`.
It cannot edit the message, call a tool, change the preference, change the target,
or authorize an IRC write. Prompt boundaries reduce risk, but model judgments
can still be mistaken; this is a relevance filter, not a security boundary.
The webhook payload remains the original message only, never the surrounding
history/preference/provider response.

### Failure, cost and replay behavior

- Each captured message for each opted-in subscription can incur a paid Jev call.
  The operator controls the key/model and must approve provider disclosure and
  costs before enabling. Tests use synthetic inputs and fake responses only.
- At most eight subscriptions classify/deliver concurrently, with ordered
  processing per subscription and the existing 10,000-event queue bound. Slow
  classification does not block WeeChat intake. There is no automatic model retry.
- The adapter has a five-second deadline, bounded HTTP response, validated public
  HTTPS destination/TLS, no redirects/environment proxies, and strict JSON choice
  parsing. Provider failures, rate limits, timeouts, missing configuration and
  malformed results **suspend the grant** without forwarding or treating the error
  as a semantic drop. Refresh reports the existing actionable `Delivery stopped`
  error; explicitly unsubscribe/resubscribe to resume future-only intake.
- A send/drop result commits before webhook delivery. Send retries and replay
  reuse that decision and byte-exact payload; drop events never reach the callback
  or reappear on replay. Dropped events advance the subscription cursor and are
  pruned under the same 24-hour/10,000 settled-event retention as delivered events.
- A crash before the decision commits can repeat a provider request (and cost),
  but cannot forward without a committed send decision. Unsubscribe waits for an
  already-started decision/send; expiry, revocation and channel scope are rechecked
  before subsequent webhook I/O. No exactly-once provider-call guarantee is made.

The SQLite change is additive (`filter_context` and `decision` columns). Back up
the private runtime DB before upgrading. Do not run an older dispatcher against
new filtered rows: it cannot interpret their decisions. Disable new grants and
explicitly unsubscribe existing filtered grants before rollback. No deployment,
provider credentials or live subscriptions are created by this PR.

Primary API references: [Choice](https://docs.typesafe.ai/primitives/choice),
[System One](https://docs.typesafe.ai/api/system-one),
[models](https://docs.typesafe.ai/models).

### Optional automatic coverage recovery

Existing clients retain the default explicit-renewal behavior. An explicitly
configured consumer may include this non-standard extension in `events/subscribe`:

```json
{"recovery":{"mode":"prove","expectedIncarnation":"<32 lowercase hex characters>"}}
```

`expectedIncarnation` is optional for first enrollment and required by a consumer
once pinned. A mismatch fails before changing the existing subscription. Omitting
`recovery` on a successful renewal opts out (sets producer recovery mode to off);
configuration changes therefore propagate at the next successful renewal, not
instantly. Expired leases do not deliver. Queue rows, flags and audit history are
preserved by opt-out. Mode
`prove` only reconciles a missing bounded-window prefix when read-only native
pages reach the exact saved intake anchor in the same native buffer epoch.
Mode `resume` additionally authorizes **acknowledged historical loss** when an
old epoch/retained prefix or legacy gap cannot be reconstructed. Do not enable it
without accepting that older messages may never be processed. It never clears
poison delivery failures or makes uncertain tool actions safe to repeat.

Every grant now includes `coverage` with `version:1`, a random persisted
`incarnation`, monotonic gap `generation`, and `status` (`continuous`, `recovering`,
`gap`, or `degraded`). Same-ID recreation changes incarnation. For a matching pinned incarnation, or explicit replay of an exact retained
sent/dropped receipt belonging to the current subscription, the response also
includes `continuity:"retained-subscription"`. Numeric cursor ranges alone are
not proof: same-ID recreation can later ACK past an old cursor. Zero, missing or
pruned legacy anchors require an explicit audited gap decision; `resume` may
acknowledge that loss but never labels it proved continuity. This proves a
retained producer identity/receipt, not that the consumer completed every
accepted task. Cursors stay opaque.

A proved recovery returns `status:"continuous"`, `proof:"retained_native_anchor"`
and `recoveredGeneration` equal to `generation`. A loss-accepting recovery returns
`status:"degraded"`, `proof:"acknowledged_loss"`, `acknowledgedGeneration` equal
to `generation`, and **retains `truncated:true`**. Historical accepted loss remains
visible after later successful recovery through `lossGeneration`. If a later gap
is proved, the response remains degraded/truncated but reports
`proof:"retained_native_anchor"` and that new `recoveredGeneration`, not a false
new loss acknowledgment. Consumers must explicitly support these
states; they must not treat every truncated grant as safe. Each newly detected
gap gets a new generation and a durable `coverage_audit` boundary/reason record.
Legacy sticky flags without an original boundary are `legacy_unknown`, never
silently promoted to proven continuity.

For opted-in subscriptions, a new gap freezes intake and delivery before newer
lines can cross missing history. Proof reads at most 20 existing native pages,
4 MiB and 15 seconds, with persisted exponential retry from 30 seconds to 15
minutes. Page/budget/temporary transport failures remain held; budget exhaustion
is not evidence that history is gone. Complete same-epoch replay commits
oldest-first with existing stable event IDs and outbox deduplication. Restart
restarts the bounded read, not event identity. No native content cache is added.

`resume` preserves all existing outbox rows and audits its recovery boundary. On
an epoch change it starts at the new tip rather than importing possibly
pre-subscription history under new IDs; on same-epoch retained-prefix loss it
keeps available post-anchor lines in order. Already-advanced legacy gaps do not
backfill older events behind newer queued positions. Opted-in expired producer
rows (including pending work after a later opt-out) are retained for explicit
consumer renewal instead of being deleted after 24 hours; the existing
100-subscription admission limit remains. Explicit
unsubscribe and access revocation keep their existing destructive semantics.

For opted-in subscriptions, allowlisted transient callback failures (408, 429,
5xx, timeout, DNS or connection failures) retry the same head event beyond the
normal eight-attempt limit, with a persisted cooldown capped at 15 minutes. The
next due time is reserved before network I/O, so a restart or uncertain response
cannot reset the cooldown. Stable event IDs let a durable consumer deduplicate
accepted deliveries. Permanent HTTP/security errors, filter failures, and legacy
unclassified exhausted/poison rows remain stopped and are never skipped. Cursor
replay does not reset existing pending retries. Without opt-in, the existing
eight-attempt limit remains.

This extension does not unlock a suspended/poison outbox, reset a consumer
conversation, or replay remote side effects. Configuration
and audit records contain no signing secrets or message text. Native pagination
continues to enforce the same channel scope and tamper/reload-bound cursors.
