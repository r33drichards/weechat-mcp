# SPDX-License-Identifier: GPL-3.0-or-later
"""Request-scoped MCP Events streams and optional owner-scoped saved IRC watches."""

import asyncio
import json
import re
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Literal
from uuid import uuid4

from jsonschema import ValidationError, validate

from mcp_events import (
    EVENT_NAME,
    INPUT_SCHEMA,
    EventError,
    canonical,
    matches,
    message_event,
    native_retention_gap,
)

LABEL = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
INBOX_SCHEMA = {
    "type": "object",
    "properties": {
        "inbox": {"type": "string", "pattern": LABEL},
        "consumer": {"type": "string", "pattern": LABEL},
        "epoch": {"type": "integer", "minimum": 0},
    },
    "required": ["inbox"],
    "additionalProperties": False,
}
INBOX_ARGUMENT_KEYS = frozenset({"inbox", "consumer", "epoch"})
MAX_RESUME_CHANNELS = 64
MAX_WATCHES = 100
MAX_STREAMS = 64
HEARTBEAT_SECONDS = 20


def _activation(*, truncated):
    return {
        "cursor": None,
        "truncated": truncated,
        "heartbeatMs": int(HEARTBEAT_SECONDS * 1000),
    }


def resolve_stream_settings(
    events_enabled: bool,
    *,
    stream_events: bool | None = None,
    agent_subscriptions: bool | None = None,
) -> tuple[bool, bool]:
    """Omitted settings inherit from MCP Events, then from the stream switch."""
    streams = events_enabled if stream_events is None else stream_events
    managed = streams if agent_subscriptions is None else agent_subscriptions
    if (streams or managed) and not events_enabled:
        raise ValueError("Event streams require MCP_EVENTS_DB")
    if managed and not streams:
        raise ValueError("MCP_AGENT_SUBSCRIPTIONS requires MCP_EVENT_STREAMS=1")
    return streams, managed


def stream_settings(env):
    def switch(name):
        if name not in env:
            return None
        if env[name] not in ("0", "1"):
            raise ValueError(f"{name} must be 0 or 1")
        return env[name] == "1"

    return resolve_stream_settings(
        bool(env.get("MCP_EVENTS_DB")),
        stream_events=switch("MCP_EVENT_STREAMS"),
        agent_subscriptions=switch("MCP_AGENT_SUBSCRIPTIONS"),
    )


def _label(value):
    if not isinstance(value, str) or not re.fullmatch(LABEL, value):
        raise EventError(-32602, "Invalid inbox or subscription ID")
    return value


def _validate(arguments):
    try:
        validate(arguments, INPUT_SCHEMA)
    except ValidationError:
        raise EventError(-32602, "Invalid channel or trigger arguments") from None
    if "jev" in arguments:
        raise EventError(-32602, "Jev filtering requires webhook delivery")


def _tip(snapshot):
    last = snapshot.get("last_assigned_id")
    return max(
        snapshot.get("evicted_through", 0),
        last + 1 if isinstance(last, int) else 0,
        max((line["sequence"] for line in snapshot["lines"]), default=0),
    )


@dataclass
class Watch:
    arguments: dict
    epoch: str
    position: int
    seen_native_line: bool
    revision: str | None = None
    truncated: bool = False


@dataclass(eq=False)
class Listener:
    owner: str
    inbox: str | None
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    channels: set[str] = field(default_factory=set)
    # Identity of the logical consumer behind this connection, when the client
    # presents one. A reconnect from the same consumer supersedes the previous
    # connection instead of failing behind its stale registration.
    consumer: str | None = None
    epoch: int | None = None
    superseded: bool = False
    # Client-presented resume positions, channel -> (native epoch, sequence).
    # Consumed per channel on the first drain that reconciles against a
    # snapshot of that channel.
    resume: dict = field(default_factory=dict)


def _parse_resume_cursor(cursor):
    """Decode a client resume cursor into {channel: (epoch, sequence)}.

    The cursor is opaque to clients; the bridge owns its format. Anything
    malformed is rejected before the stream attaches so a bad cursor can
    never silently disable replay.
    """
    if cursor is None:
        return {}
    try:
        decoded = json.loads(cursor)
        channels = decoded["channels"]
        if not isinstance(channels, dict) or len(channels) > MAX_RESUME_CHANNELS:
            raise ValueError("bad channel map")
        resume = {}
        for channel, entry in channels.items():
            if not isinstance(channel, str) or not isinstance(entry, dict):
                raise ValueError("bad channel entry")
            epoch, seq = entry["epoch"], entry["seq"]
            if (
                not isinstance(epoch, str)
                or isinstance(seq, bool)
                or not isinstance(seq, int)
                or seq < 0
            ):
                raise ValueError("bad channel position")
            resume[channel] = (epoch, seq)
        return resume
    except (ValueError, KeyError, TypeError, AttributeError):
        raise EventError(-32602, "Invalid resume cursor") from None


class EventStreams:
    """Each stream reads from native history. Only named inboxes persist cursors."""

    def __init__(self, manager, managed=True):
        self.manager = manager
        self.db = manager.db
        self.managed = managed
        self.listeners: set[Listener] = set()
        self.closed = False
        if managed:
            with self.db:
                self.db.execute("""
                    CREATE TABLE IF NOT EXISTS stream_watches (
                        owner TEXT NOT NULL, inbox TEXT NOT NULL, id TEXT NOT NULL,
                        arguments TEXT NOT NULL, enabled INTEGER NOT NULL,
                        epoch TEXT NOT NULL, position INTEGER NOT NULL,
                        seen_native_line INTEGER NOT NULL DEFAULT 0,
                        revision TEXT UNIQUE NOT NULL, truncated INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY(owner, inbox, id)
                    )
                """)
                columns = self.db.execute("PRAGMA table_info(stream_watches)")
                if "seen_native_line" not in {column["name"] for column in columns}:
                    # Older watches lack evidence of an empty baseline. Check
                    # their nonzero positions conservatively on next delivery.
                    self.db.execute(
                        "ALTER TABLE stream_watches ADD COLUMN seen_native_line INTEGER NOT NULL DEFAULT 1"
                    )
                for row in self.db.execute(
                    "SELECT DISTINCT owner FROM stream_watches"
                ).fetchall():
                    if not manager.owner_allowed(row["owner"]):
                        self.db.execute(
                            "DELETE FROM stream_watches WHERE owner=?", (row["owner"],)
                        )

    def catalog(self, event):
        schema = event["inputSchema"]
        description = (
            "Incoming messages or nick mentions on an explicitly requested IRC channel. "
            "Optional sender_nicks restricts delivery to those senders. "
            "Exclude own messages and status lines. Cancel events/stream to stop listening. "
            "Use events/unsubscribe for webhooks. Jev filters are webhook-only."
        )
        if self.managed:
            schema = {"type": "object", "oneOf": [schema, INBOX_SCHEMA]}
            description += (
                " The inbox argument selects agent-managed watches for streaming only."
            )
        return {
            **event,
            "description": description,
            "delivery": ["webhook", "push"],
            "inputSchema": schema,
        }

    def _key(self, owner, inbox):
        self.manager._owner(owner)
        if not self.managed:
            raise EventError(-32001, "Agent subscriptions are disabled")
        return owner, _label(inbox)

    def _changed(self, owner, inbox):
        for listener in self.listeners:
            if listener.superseded:
                continue
            if (listener.owner, listener.inbox) == (owner, inbox):
                listener.wake.set()

    def list_watches(self, owner, inbox):
        rows = self.db.execute(
            "SELECT * FROM stream_watches WHERE owner=? AND inbox=? ORDER BY id",
            self._key(owner, inbox),
        )
        return [
            {
                "id": row["id"],
                **json.loads(row["arguments"]),
                "enabled": bool(row["enabled"]),
                "truncated": bool(row["truncated"]),
            }
            for row in rows
        ]

    async def put(self, owner, inbox, ident, arguments):
        key = (*self._key(owner, inbox), _label(ident))
        _validate(arguments)
        snapshot = await self.manager._history(arguments["channel_id"])
        self.manager._owner(owner)
        serialized = canonical(arguments)
        with self.db:
            previous = self.db.execute(
                "SELECT arguments FROM stream_watches WHERE owner=? AND inbox=? AND id=?",
                key,
            ).fetchone()
            if previous and serialized == previous["arguments"]:
                # Repeated calls must not rewind a cursor or reactivate a paused rule.
                return
            if (
                not previous
                and self.db.execute(
                    "SELECT count(*) FROM stream_watches WHERE owner=?", (owner,)
                ).fetchone()[0]
                >= MAX_WATCHES
            ):
                raise EventError(-32602, "Saved subscription limit reached")
            self.db.execute(
                """
                INSERT INTO stream_watches(owner,inbox,id,arguments,enabled,epoch,position,seen_native_line,revision)
                VALUES(?,?,?,?,1,?,?,?,?)
                ON CONFLICT(owner,inbox,id) DO UPDATE SET arguments=excluded.arguments,
                    epoch=excluded.epoch, position=excluded.position,
                    seen_native_line=excluded.seen_native_line,
                    revision=excluded.revision, truncated=0
                """,
                (
                    *key,
                    serialized,
                    snapshot["epoch"],
                    _tip(snapshot),
                    bool(snapshot["lines"]),
                    uuid4().hex,
                ),
            )
        self._changed(owner, inbox)

    async def toggle(self, owner, inbox, ident, enabled):
        key = (*self._key(owner, inbox), _label(ident))
        row = self.db.execute(
            "SELECT * FROM stream_watches WHERE owner=? AND inbox=? AND id=?", key
        ).fetchone()
        if not row:
            raise EventError(-32602, "Unknown saved subscription")
        if bool(row["enabled"]) == enabled:
            return
        # Resume at the current tip. A pause explicitly excludes intervening traffic.
        if enabled:
            snapshot = await self.manager._history(
                json.loads(row["arguments"])["channel_id"]
            )
            epoch, position = snapshot["epoch"], _tip(snapshot)
            seen = bool(snapshot["lines"])
        else:
            epoch, position = row["epoch"], row["position"]
            seen = row["seen_native_line"]
        self.manager._owner(owner)
        with self.db:
            result = self.db.execute(
                """
                UPDATE stream_watches SET enabled=?,epoch=?,position=?,seen_native_line=?,revision=?,truncated=0
                WHERE revision=?
                """,
                (enabled, epoch, position, seen, uuid4().hex, row["revision"]),
            )
            if result.rowcount != 1:
                raise EventError(-32602, "Saved subscription changed during update")
        self._changed(owner, inbox)

    def remove(self, owner, inbox, ident):
        key = (*self._key(owner, inbox), _label(ident))
        with self.db:
            self.db.execute(
                "DELETE FROM stream_watches WHERE owner=? AND inbox=? AND id=?", key
            )
        self._changed(owner, inbox)

    def notify(self, channel):
        for listener in self.listeners:
            if not listener.superseded and channel in listener.channels:
                listener.wake.set()

    def close(self):
        self.closed = True
        for listener in self.listeners:
            listener.wake.set()

    def _watches(self, listener):
        data = self.db.execute(
            "SELECT * FROM stream_watches WHERE owner=? AND inbox=? AND enabled=1",
            self._key(listener.owner, listener.inbox),
        )
        return [
            Watch(
                json.loads(row["arguments"]),
                row["epoch"],
                row["position"],
                bool(row["seen_native_line"]),
                row["revision"],
                bool(row["truncated"]),
            )
            for row in data
        ]

    def _current(self, watch):
        return (
            watch.revision is None
            or self.db.execute(
                "SELECT 1 FROM stream_watches WHERE revision=?", (watch.revision,)
            ).fetchone()
            is not None
        )

    def _save(self, watches):
        updates = [
            (w.epoch, w.position, w.seen_native_line, w.truncated, w.revision)
            for w in watches
            if w.revision is not None
        ]
        if not updates:
            return
        with self.db:
            self.db.executemany(
                "UPDATE stream_watches SET epoch=?,position=?,seen_native_line=?,truncated=? WHERE revision=?",
                updates,
            )

    async def _drain(self, listener, watches, send):
        if listener.superseded:
            return False
        grouped = defaultdict(list)
        for watch in watches:
            grouped[watch.arguments["channel_id"]].append(watch)
        listener.channels = set(grouped)
        for channel, rules in grouped.items():
            try:
                snapshot = await self.manager._history(channel)
            except (ConnectionError, asyncio.TimeoutError):
                # A configured buffer can be absent while IRC reconnects.
                continue
            except EventError:
                listener.resume.pop(channel, None)
                # The channel has left the exposed scope. Never restore an old grant
                # merely because the same channel is exposed again in the future.
                if listener.inbox is None:
                    return False
                with self.db:
                    self.db.executemany(
                        "DELETE FROM stream_watches WHERE revision=?",
                        [(w.revision,) for w in rules],
                    )
                continue
            self.manager._owner(listener.owner)
            resume_entry = listener.resume.pop(channel, None)
            rules = [w for w in rules if self._current(w)]
            gap = False
            evicted = snapshot.get("evicted_through", 0)
            for rule in rules:
                if (
                    resume_entry is not None
                    and resume_entry[0] == rule.epoch
                    and resume_entry[1] < rule.position
                ):
                    # The saved position records what was handed to a
                    # transport, not what the client received: a dead
                    # connection can accept a send the client never sees.
                    # Rewind to the last position the client confirmed so
                    # this drain replays the difference. The retention and
                    # epoch checks below still bound the rewind.
                    rule.position = resume_entry[1]
                if snapshot["epoch"] != rule.epoch:
                    gap = rule.truncated = True
                    rule.epoch, rule.position = snapshot["epoch"], _tip(snapshot)
                    rule.seen_native_line = False
                elif evicted > rule.position or native_retention_gap(
                    snapshot, rule.position, rule.seen_native_line
                ):
                    gap = rule.truncated = True
                    rule.position = max(rule.position, evicted)
                if snapshot["lines"]:
                    rule.seen_native_line = True
            if gap:
                await send("active", _activation(truncated=True))
                self.manager._owner(listener.owner)
                rules = [w for w in rules if self._current(w)]
            for line in snapshot["lines"]:
                if self.closed or listener.superseded:
                    return False
                pending = [w for w in rules if w.position < line["sequence"]]
                if not pending:
                    continue
                # A single line can match several filters. Emit it once per inbox.
                if any(
                    matches(w.arguments, line, snapshot.get("own_nick", ""))
                    for w in pending
                ):
                    _, event = message_event(
                        channel, snapshot, line, self.manager.clock
                    )
                    await send("event", {**event, "cursor": None})
                    if listener.superseded:
                        # A replacement connection owns delivery now. Leave
                        # the saved position behind this event so the new
                        # listener replays it rather than trusting a send
                        # whose connection was just replaced.
                        return False
                    self.manager._owner(listener.owner)
                    for rule in pending:
                        rule.position = line["sequence"]
                    self._save(pending)
                    # A tool can pause, replace or delete a watch during the write.
                    rules = [w for w in rules if self._current(w)]
                else:
                    for rule in pending:
                        rule.position = line["sequence"]
            if listener.superseded:
                return False
            self._save(rules)
        return True

    async def stream(self, owner, name, arguments, send, cursor=None):
        self.manager._owner(owner)
        if name != EVENT_NAME:
            raise EventError(-32602, "Unknown event name")
        if self.closed or len(self.listeners) >= MAX_STREAMS:
            raise EventError(-32000, "Event stream unavailable")
        # Validate the resume cursor before anything attaches so a malformed
        # cursor fails the request instead of silently disabling replay.
        resume = _parse_resume_cursor(cursor)
        inbox = None
        consumer = epoch = None
        if "inbox" in arguments:
            if not set(arguments) <= INBOX_ARGUMENT_KEYS:
                raise EventError(-32602, "Invalid inbox stream arguments")
            _, inbox = self._key(owner, arguments["inbox"])
            if arguments.get("consumer") is not None:
                consumer = _label(arguments["consumer"])
            epoch = arguments.get("epoch")
            if epoch is not None and (
                isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0
            ):
                raise EventError(-32602, "Invalid stream epoch")
            for existing in list(self.listeners):
                if (existing.owner, existing.inbox) != (owner, inbox):
                    continue
                if existing.superseded:
                    continue
                # Replace-on-reconnect: a reconnect from the same logical
                # consumer takes over the inbox immediately. The previous
                # connection may be a corpse the transport has not reaped
                # yet; waiting for it would strand every retry behind a
                # registration that can no longer deliver. Anonymous
                # attaches keep the historical one-listener rule, and a
                # different identified consumer is never displaced.
                identified = consumer is not None and (
                    existing.consumer is None or existing.consumer == consumer
                )
                fresh = (
                    epoch is None or existing.epoch is None or epoch >= existing.epoch
                )
                if not (identified and fresh):
                    raise EventError(-32602, "This inbox already has a listener")
                existing.superseded = True
                existing.wake.set()
        else:
            if resume:
                raise EventError(-32602, "Resume cursor requires a named inbox")
            _validate(arguments)
        listener = Listener(owner, inbox, consumer=consumer, epoch=epoch, resume=resume)
        self.listeners.add(listener)
        try:
            direct = []
            if inbox is None:
                listener.channels.add(arguments["channel_id"])
                snapshot = await self.manager._history(arguments["channel_id"])
                direct.append(
                    Watch(
                        arguments,
                        snapshot["epoch"],
                        _tip(snapshot),
                        bool(snapshot["lines"]),
                    )
                )
            self.manager._owner(owner)
            await send("active", _activation(truncated=False))
            loop = asyncio.get_running_loop()
            heartbeat = loop.time() + HEARTBEAT_SECONDS
            while not self.closed and not listener.superseded:
                listener.wake.clear()
                self.manager._owner(owner)
                watches = self._watches(listener) if inbox is not None else direct
                if not await self._drain(listener, watches, send):
                    break
                if self.closed or listener.superseded:
                    break
                # A coalesced wake bounds memory even while the transport is slow.
                # Periodic reconciliation also recovers a lost notification.
                timer = loop.call_at(heartbeat, listener.wake.set)
                try:
                    await listener.wake.wait()
                finally:
                    timer.cancel()
                if (
                    loop.time() >= heartbeat
                    and not self.closed
                    and not listener.superseded
                ):
                    self.manager._owner(owner)
                    await send("heartbeat", {"cursor": None})
                    heartbeat = loop.time() + HEARTBEAT_SECONDS
            if self.closed:
                error = {"code": -32603, "message": "Event service stopped"}
            elif listener.superseded:
                error = {"code": -32025, "message": "Event stream superseded"}
            else:
                error = {"code": -32024, "message": "Channel access revoked"}
            await send("terminated", {"error": error})
        finally:
            self.listeners.discard(listener)


def install_subscription_tools(server, streams, principal):
    """No caller-provided owner, callback URL, credentials or arbitrary destination."""
    if not streams.managed:
        return

    from fastmcp.exceptions import ToolError

    @contextmanager
    def authenticated_owner():
        try:
            yield principal()
        except EventError as error:
            raise ToolError(error.message) from None
        except (ConnectionError, asyncio.TimeoutError):
            raise ToolError("IRC channel temporarily unavailable") from None
        except Exception:
            raise ToolError("Subscription request failed") from None

    @server.tool(name="weechat_subscription_list")
    async def list_subscriptions(inbox: str) -> list[dict]:
        """List this owner's saved IRC watches in a named inbox, including paused watches."""
        with authenticated_owner() as owner:
            return streams.list_watches(owner, inbox)

    @server.tool(name="weechat_subscription_set")
    async def set_subscription(
        inbox: str,
        id: str,
        channel_id: str,
        trigger: Literal["message", "mention"],
        nick: str | None = None,
        sender_nicks: list[str] | None = None,
    ) -> dict:
        """Save or replace a requested watch on an exposed IRC channel. Supply nick only for mention. Optional sender_nicks restricts delivery to those senders. A new watch starts now. Replacing a paused watch leaves it paused."""
        args = {"channel_id": channel_id, "trigger": trigger}
        if nick is not None:
            args["nick"] = nick
        if sender_nicks is not None:
            args["sender_nicks"] = sender_nicks
        with authenticated_owner() as owner:
            await streams.put(owner, inbox, id, args)
        return {"id": id, "saved": True}

    @server.tool(name="weechat_subscription_toggle")
    async def toggle_subscription(inbox: str, id: str, enabled: bool) -> dict:
        """Pause or resume a saved IRC watch. Resume skips messages received while paused."""
        with authenticated_owner() as owner:
            await streams.toggle(owner, inbox, id, enabled)
        return {"id": id, "enabled": enabled}

    @server.tool(name="weechat_subscription_remove")
    async def remove_subscription(inbox: str, id: str) -> dict:
        """Remove a saved IRC watch from this owner's named inbox."""
        with authenticated_owner() as owner:
            streams.remove(owner, inbox, id)
        return {"id": id, "removed": True}
