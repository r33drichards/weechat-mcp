# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline stream lifecycle, restart and MCP tool tests."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastmcp import Client
from mcp.shared.exceptions import MCPError

from bridge import create_server
from event_streams import EventStreams, stream_settings
from mcp_events import EVENT_NAME, EventError, EventManager
from test_event_bridge import LocalBackend
from test_event_protocol import request
from test_mcp_events import CHANNEL, Backend, Sender

MESSAGES = {"channel_id": CHANNEL, "trigger": "message"}
MENTIONS = {"channel_id": CHANNEL, "trigger": "mention", "nick": "codex"}
INBOX = {"inbox": "codex"}


class StreamSettingsTests(unittest.TestCase):
    def test_defaults_follow_event_storage_and_the_parent_switch(self):
        db = {"MCP_EVENTS_DB": "/data/events.sqlite"}
        self.assertEqual(stream_settings({}), (False, False))
        self.assertEqual(stream_settings({"MCP_EVENTS_DB": ""}), (False, False))
        self.assertEqual(stream_settings(db), (True, True))
        for streams in (None, "0", "1"):
            for managed in (None, "0", "1"):
                settings = db.copy()
                if streams is not None:
                    settings["MCP_EVENT_STREAMS"] = streams
                if managed is not None:
                    settings["MCP_AGENT_SUBSCRIPTIONS"] = managed
                with self.subTest(streams=streams, managed=managed):
                    if streams == "0" and managed == "1":
                        with self.assertRaises(ValueError):
                            stream_settings(settings)
                    else:
                        self.assertEqual(
                            stream_settings(settings),
                            (streams != "0", streams != "0" and managed != "0"),
                        )

    def test_explicit_disable_without_storage_is_valid(self):
        self.assertEqual(stream_settings({"MCP_EVENT_STREAMS": "0"}), (False, False))
        self.assertEqual(
            stream_settings({"MCP_AGENT_SUBSCRIPTIONS": "0"}), (False, False)
        )

    def test_explicit_enable_requires_storage_and_flags_are_strict(self):
        db = {"MCP_EVENTS_DB": "/data/events.sqlite"}
        for env in (
            {"MCP_EVENT_STREAMS": "1"},
            {"MCP_AGENT_SUBSCRIPTIONS": "1"},
            {"MCP_EVENTS_DB": "", "MCP_EVENT_STREAMS": "1"},
            {**db, "MCP_EVENT_STREAMS": "true"},
            {**db, "MCP_AGENT_SUBSCRIPTIONS": "yes"},
            {"MCP_AGENT_SUBSCRIPTIONS": ""},
            {"MCP_EVENT_STREAMS": ""},
        ):
            with self.subTest(env=env), self.assertRaises(ValueError):
                stream_settings(env)


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "events.sqlite")
        self.backend = Backend()
        self.allowed = {"owner", "other"}
        self.sender = Sender()
        self.open()
        self.frames = asyncio.Queue()
        self.tasks = []

    def open(self, managed=True):
        self.manager = EventManager(
            self.path, self.backend, self.allowed.__contains__, sender=self.sender
        )
        self.streams = EventStreams(self.manager, managed=managed)

    async def asyncTearDown(self):
        self.streams.close()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.manager.close()
        self.assertFalse(self.sender.requests)

    async def send(self, phase, params):
        self.frames.put_nowait((phase, params))

    async def receive(self, expected):
        phase, params = await asyncio.wait_for(self.frames.get(), 3)
        self.assertEqual(phase, expected)
        return params

    async def listen(self, arguments=INBOX):
        task = asyncio.create_task(
            self.streams.stream("owner", EVENT_NAME, arguments, self.send)
        )
        self.tasks.append(task)
        active = await self.receive("active")
        self.assertIsNone(active["cursor"])
        self.assertFalse(active["truncated"])
        self.assertGreater(active["heartbeatMs"], 0)
        return task

    async def stop(self, task):
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.streams.listeners)

    async def test_direct_future_only_mentions_and_disconnect(self):
        self.backend.message(1, "codex: old")
        task = await self.listen(MENTIONS)
        self.backend.message(2, "codexes")
        self.backend.message(3, "codex: self", nick="DOT")
        self.backend.message(4, "codex: status")
        self.backend.snapshots[CHANNEL]["lines"][-1]["is_message"] = False
        self.backend.message(5, "hello @CODEX")
        self.streams.notify(CHANNEL)
        event = await self.receive("event")
        self.assertIsNone(event["cursor"])
        self.assertEqual(event["name"], EVENT_NAME)
        self.assertEqual(
            event["data"],
            {
                "channel_id": CHANNEL,
                "nick": "alice",
                "text": "hello @CODEX",
                "message_id": "epoch1:5",
            },
        )
        self.assertTrue(event["eventId"].startswith("evt_"))
        self.streams.close()
        await asyncio.wait_for(task, 3)
        terminated = await self.receive("terminated")
        self.assertEqual(terminated["error"]["code"], -32603)
        self.assertFalse(self.streams.listeners)

    async def test_restart_replays_only_retained_unseen_messages_once_per_inbox(self):
        self.backend.message(1)
        await self.streams.put("owner", "codex", "all", MESSAGES)
        await self.streams.put("owner", "codex", "mention", MENTIONS)
        self.backend.message(2, "codex hello")
        task = await self.listen()
        self.assertEqual(
            (await self.receive("event"))["data"]["message_id"], "epoch1:2"
        )
        await self.stop(task)
        await self.manager.close()
        self.backend.message(3, "offline")
        self.open()
        # Retrying set after a restart must not reset an existing cursor.
        await self.streams.put("owner", "codex", "all", MESSAGES)
        self.assertEqual(len(self.streams.list_watches("owner", "codex")), 2)
        task = await self.listen()
        self.assertEqual((await self.receive("event"))["data"]["text"], "offline")
        with self.assertRaises(EventError):
            await self.streams.stream("owner", EVENT_NAME, INBOX, self.send)
        await self.stop(task)
        self.assertTrue(self.frames.empty())

    async def test_live_edits_pause_survives_restart_and_remove_is_idempotent(self):
        task = await self.listen()
        await self.streams.put("owner", "codex", "news", MESSAGES)
        self.backend.message(1, "first")
        self.streams.notify(CHANNEL)
        await self.receive("event")
        await self.streams.toggle("owner", "codex", "news", False)
        await self.stop(task)
        await self.manager.close()
        self.open()
        await self.streams.put("owner", "codex", "news", MENTIONS)
        self.assertFalse(self.streams.list_watches("owner", "codex")[0]["enabled"])
        self.backend.message(2, "codex paused")
        await self.streams.toggle("owner", "codex", "news", True)
        self.backend.message(3, "other")
        self.backend.message(4, "codex resumed")
        task = await self.listen()
        self.assertEqual((await self.receive("event"))["data"]["text"], "codex resumed")
        for _ in range(2):
            self.streams.remove("owner", "codex", "news")
        self.assertFalse(self.streams.list_watches("owner", "codex"))
        await self.stop(task)

    async def test_failed_write_keeps_cursor_and_stable_event_id(self):
        await self.streams.put("owner", "codex", "news", MESSAGES)
        self.backend.message(1)

        async def fail(phase, params):
            if phase == "event":
                await self.send(phase, params)
                raise ConnectionError("disconnected")

        with self.assertRaises(ConnectionError):
            await self.streams.stream("owner", EVENT_NAME, INBOX, fail)
        expected = await self.receive("event")
        task = await self.listen()
        self.assertEqual(await self.receive("event"), expected)
        await self.stop(task)

    async def test_pause_during_send_stops_following_lines(self):
        await self.streams.put("owner", "codex", "news", MESSAGES)
        self.backend.message(1)
        self.backend.message(2)

        async def pause(phase, params):
            await self.send(phase, params)
            if phase == "event":
                await self.streams.toggle("owner", "codex", "news", False)

        task = asyncio.create_task(
            self.streams.stream("owner", EVENT_NAME, INBOX, pause)
        )
        self.tasks.append(task)
        await self.receive("active")
        await self.receive("event")
        self.streams.close()
        await asyncio.wait_for(task, 3)
        await self.receive("terminated")

    async def test_epoch_change_rebaselines_and_indicates_gap(self):
        await self.streams.put("owner", "codex", "news", MESSAGES)
        self.backend.snapshots[CHANNEL]["epoch"] = "new"
        self.backend.message(1, "unknown history")
        task = await self.listen()
        self.assertTrue((await self.receive("active"))["truncated"])
        self.backend.message(2, "current")
        self.streams.notify(CHANNEL)
        self.assertEqual((await self.receive("event"))["data"]["text"], "current")
        self.assertTrue(self.streams.list_watches("owner", "codex")[0]["truncated"])
        await self.stop(task)

    async def test_eviction_marks_gap_and_keeps_available_tail(self):
        await self.streams.put("owner", "codex", "news", MESSAGES)
        self.backend.snapshots[CHANNEL]["evicted_through"] = 4
        self.backend.message(5, "retained")
        task = await self.listen()
        self.assertTrue((await self.receive("active"))["truncated"])
        self.assertEqual((await self.receive("event"))["data"]["text"], "retained")
        self.assertTrue(self.streams.list_watches("owner", "codex")[0]["truncated"])
        await self.stop(task)

    async def test_native_retention_gap_on_restart_keeps_first_retained_line(self):
        self.backend.message(1001)
        await self.streams.put("owner", "codex", "news", MESSAGES)
        await self.manager.close()
        # The remaining lines fit in a single page, so no snapshot eviction.
        self.backend.snapshots[CHANNEL].update(lines=[], native_retained_from=2000)
        self.backend.message(2001, "retained")
        self.open()
        task = await self.listen()
        self.assertTrue((await self.receive("active"))["truncated"])
        self.assertEqual((await self.receive("event"))["data"]["text"], "retained")
        await self.stop(task)
        await self.manager.close()
        self.open()
        self.assertTrue(self.streams.list_watches("owner", "codex")[0]["truncated"])
        task = await self.listen()
        await self.stop(task)
        self.assertTrue(self.frames.empty())

    async def test_legacy_watch_keeps_cursor_and_checks_retention_after_upgrade(self):
        self.backend.message(1001)
        await self.streams.put("owner", "codex", "news", MESSAGES)
        self.manager.db.execute(
            "ALTER TABLE stream_watches DROP COLUMN seen_native_line"
        )
        await self.manager.close()
        self.backend.snapshots[CHANNEL].update(lines=[], native_retained_from=2000)
        self.backend.message(2001, "retained")
        self.open()
        task = await self.listen()
        self.assertTrue((await self.receive("active"))["truncated"])
        self.assertEqual((await self.receive("event"))["data"]["text"], "retained")
        await self.stop(task)

    async def test_first_sparse_id_after_empty_start_is_not_a_gap(self):
        snapshot = self.backend.snapshots[CHANNEL]
        snapshot["last_assigned_id"] = 500
        await self.streams.put("owner", "codex", "news", MESSAGES)
        await self.manager.close()
        self.open()
        snapshot["native_retained_from"] = 1000000
        self.backend.message(1000001, "first")
        task = await self.listen()
        self.assertEqual((await self.receive("event"))["data"]["text"], "first")
        self.assertFalse(self.streams.list_watches("owner", "codex")[0]["truncated"])
        await self.stop(task)
        await self.manager.close()
        self.open()
        snapshot.update(lines=[], native_retained_from=2000000)
        self.backend.message(2000001, "later")
        task = await self.listen()
        self.assertTrue((await self.receive("active"))["truncated"])
        self.assertEqual((await self.receive("event"))["data"]["text"], "later")
        await self.stop(task)

    async def test_heartbeat_reconciles_missed_buffer_update_after_outage(self):
        await self.streams.put("owner", "codex", "news", MESSAGES)
        self.backend.message(1, "after reconnect")
        with patch("event_streams.HEARTBEAT_SECONDS", 0.05):
            with patch.object(self.backend, "request", side_effect=ConnectionError):
                task = await self.listen()
                self.assertEqual(len(self.streams.list_watches("owner", "codex")), 1)
            self.assertEqual(await self.receive("heartbeat"), {"cursor": None})
            self.assertEqual(
                (await self.receive("event"))["data"]["text"], "after reconnect"
            )
            await self.stop(task)

    async def test_owner_scope_and_revocation(self):
        await self.streams.put("owner", "codex", "news", MESSAGES)
        self.assertFalse(self.streams.list_watches("other", "codex"))
        self.assertFalse(self.streams.list_watches("owner", "another"))
        self.streams.remove("other", "codex", "news")
        with self.assertRaises(EventError):
            await self.streams.toggle("other", "codex", "news", False)
        self.assertTrue(self.streams.list_watches("owner", "codex")[0]["enabled"])
        self.allowed.remove("owner")
        with self.assertRaises(EventError):
            await self.streams.stream("owner", EVENT_NAME, INBOX, self.send)
        await self.manager.close()
        self.open()
        self.allowed.add("owner")
        self.assertFalse(self.streams.list_watches("owner", "codex"))

    async def test_scope_revocation_drops_saved_watch(self):
        await self.streams.put("owner", "codex", "news", MESSAGES)
        self.backend.snapshots.clear()
        task = await self.listen()
        self.assertEqual(self.streams.list_watches("owner", "codex"), [])
        await self.stop(task)

    async def test_validation_and_disabled_feature(self):
        for arguments in (
            {**MENTIONS, "channel_id": "irc.test.#notallowed"},
            {**MESSAGES, "nick": "extra"},
            {**MESSAGES, "jev": {"preference": "filter"}},
            {**MESSAGES, "owner": "other"},
            {"inbox": ""},
        ):
            with self.subTest(arguments=arguments), self.assertRaises(EventError):
                await self.streams.stream("owner", EVENT_NAME, arguments, self.send)
        self.assertFalse(self.streams.listeners)
        with patch("event_streams.MAX_WATCHES", 1):
            await self.streams.put("owner", "codex", "news", MESSAGES)
            with self.assertRaises(EventError):
                await self.streams.put("owner", "elsewhere", "another", MESSAGES)
        await self.manager.close()
        self.open(managed=False)
        with self.assertRaises(EventError):
            await self.streams.stream("owner", EVENT_NAME, INBOX, self.send)
        with self.assertRaises(EventError):
            await self.streams.put("owner", "codex", "news", MESSAGES)
        await self.manager.close()
        self.open()
        self.assertEqual(len(self.streams.list_watches("owner", "codex")), 1)

    async def collect(self):
        frames = asyncio.Queue()

        async def send(phase, params):
            frames.put_nowait((phase, params))

        return frames, send

    async def next_frame(self, frames, expected):
        phase, params = await asyncio.wait_for(frames.get(), 3)
        self.assertEqual(phase, expected)
        return params

    async def attach(self, arguments, send, cursor=None):
        task = asyncio.create_task(
            self.streams.stream("owner", EVENT_NAME, arguments, send, cursor=cursor)
        )
        self.tasks.append(task)
        return task

    async def test_same_consumer_reconnect_supersedes_stale_listener(self):
        await self.streams.put("owner", "codex", "all", MESSAGES)
        frames_a, send_a = await self.collect()
        task_a = await self.attach(
            {"inbox": "codex", "consumer": "codex-app", "epoch": 1}, send_a
        )
        await self.next_frame(frames_a, "active")
        frames_b, send_b = await self.collect()
        task_b = await self.attach(
            {"inbox": "codex", "consumer": "codex-app", "epoch": 2}, send_b
        )
        await self.next_frame(frames_b, "active")
        terminated = await self.next_frame(frames_a, "terminated")
        self.assertEqual(terminated["error"]["code"], -32025)
        await asyncio.wait_for(task_a, 3)
        # Delivery belongs to the replacement connection only.
        self.backend.message(1, "after takeover")
        self.streams.notify(CHANNEL)
        event = await self.next_frame(frames_b, "event")
        self.assertEqual(event["data"]["text"], "after takeover")
        self.assertTrue(frames_a.empty())
        await self.stop(task_b)

    async def test_other_or_anonymous_consumer_cannot_supersede(self):
        frames_a, send_a = await self.collect()
        task_a = await self.attach(
            {"inbox": "codex", "consumer": "codex-app", "epoch": 1}, send_a
        )
        await self.next_frame(frames_a, "active")
        for arguments in (
            {"inbox": "codex", "consumer": "someone-else", "epoch": 2},
            {"inbox": "codex"},
            {"inbox": "codex", "consumer": "codex-app", "epoch": 0},
        ):
            with self.subTest(arguments=arguments), self.assertRaises(EventError):
                await self.streams.stream("owner", EVENT_NAME, arguments, self.send)
        self.assertFalse(task_a.done())
        await self.stop(task_a)

    async def test_identified_attach_supersedes_anonymous_listener(self):
        task_a = await self.listen()
        frames_b, send_b = await self.collect()
        task_b = await self.attach(
            {"inbox": "codex", "consumer": "codex-app", "epoch": 1}, send_b
        )
        await self.next_frame(frames_b, "active")
        terminated = await self.receive("terminated")
        self.assertEqual(terminated["error"]["code"], -32025)
        await asyncio.wait_for(task_a, 3)
        await self.stop(task_b)

    async def test_resume_cursor_replays_what_the_client_never_saw(self):
        await self.streams.put("owner", "codex", "all", MESSAGES)
        task = await self.listen()
        self.backend.message(1, "first")
        self.backend.message(2, "second")
        self.streams.notify(CHANNEL)
        await self.receive("event")
        await self.receive("event")
        await self.stop(task)
        # The bridge handed both events to the transport, so its saved watch
        # position is 2. A client that only confirmed sequence 1 must be
        # replayed sequence 2, and only sequence 2, on its next attach.
        cursor = json.dumps({"channels": {CHANNEL: {"epoch": "epoch1", "seq": 1}}})
        frames, send = await self.collect()
        task = await self.attach(INBOX, send, cursor=cursor)
        await self.next_frame(frames, "active")
        replayed = await self.next_frame(frames, "event")
        self.assertEqual(replayed["data"]["text"], "second")
        self.assertEqual(replayed["data"]["message_id"], "epoch1:2")
        self.backend.message(3, "third")
        self.streams.notify(CHANNEL)
        live = await self.next_frame(frames, "event")
        self.assertEqual(live["data"]["text"], "third")
        await self.stop(task)

    async def test_resume_cursor_at_tip_replays_nothing(self):
        await self.streams.put("owner", "codex", "all", MESSAGES)
        self.backend.message(1, "seen")
        task = await self.listen()
        self.streams.notify(CHANNEL)
        await self.receive("event")
        await self.stop(task)
        cursor = json.dumps({"channels": {CHANNEL: {"epoch": "epoch1", "seq": 1}}})
        frames, send = await self.collect()
        task = await self.attach(INBOX, send, cursor=cursor)
        await self.next_frame(frames, "active")
        self.backend.message(2, "new")
        self.streams.notify(CHANNEL)
        event = await self.next_frame(frames, "event")
        self.assertEqual(event["data"]["text"], "new")
        await self.stop(task)

    async def test_resume_cursor_validation(self):
        for cursor in (
            "not-a-bridge-checkpoint",
            json.dumps({"channels": {CHANNEL: {"epoch": "epoch1", "seq": -1}}}),
            json.dumps({"channels": {CHANNEL: {"epoch": 7, "seq": 1}}}),
            json.dumps({"channels": []}),
        ):
            with self.subTest(cursor=cursor), self.assertRaises(EventError):
                await self.streams.stream(
                    "owner", EVENT_NAME, INBOX, self.send, cursor=cursor
                )
        with self.assertRaises(EventError):
            await self.streams.stream(
                "owner",
                EVENT_NAME,
                MENTIONS,
                self.send,
                cursor=json.dumps(
                    {"channels": {CHANNEL: {"epoch": "epoch1", "seq": 0}}}
                ),
            )
        self.assertFalse(self.streams.listeners)


class ToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.backend = LocalBackend()
        self.manager = EventManager(
            str(Path(directory.name) / "events.sqlite"),
            self.backend,
            lambda owner: owner == "owner",
            sender=Sender(),
        )
        self.addAsyncCleanup(self.manager.close)

    def server(self, streams=None, managed=None):
        return create_server(
            self.backend,
            event_manager=self.manager,
            event_principal=lambda: "owner",
            stream_events=streams,
            agent_subscriptions=managed,
        )

    async def test_direct_stream_does_not_require_agent_storage(self):
        streams = EventStreams(self.manager, managed=False)
        received = []

        async def send(phase, params):
            received.append(phase)
            if phase == "active":
                self.backend.api.w.add_line("hello")
            elif phase == "event":
                streams.close()

        await asyncio.wait_for(
            streams.stream(
                "owner",
                EVENT_NAME,
                {**MESSAGES, "channel_id": "irc.railway.#wchat"},
                send,
            ),
            3,
        )
        self.assertEqual(received, ["active", "event", "terminated"])
        self.assertIsNone(
            self.manager.db.execute(
                "SELECT name FROM sqlite_master WHERE name='stream_watches'"
            ).fetchone()
        )

    async def test_without_event_manager_no_streams_or_watch_tools_are_exposed(self):
        async with Client(create_server(self.backend)) as client:
            info = await client.session.send_discover("2026-07-28")
            self.assertNotIn(
                "io.modelcontextprotocol/events",
                info["capabilities"].get("extensions", {}),
            )
            names = [tool.name for tool in await client.list_tools()]
            self.assertFalse(
                any(name.startswith("weechat_subscription_") for name in names)
            )
        with self.assertRaises(ValueError):
            create_server(self.backend, stream_events=True)

    async def test_event_server_defaults_to_streams_and_an_empty_inbox(self):
        server = create_server(
            self.backend, event_manager=self.manager, event_principal=lambda: "owner"
        )
        async with Client(server) as client:
            event = (await request(client, "events/list", {}))["events"][0]
            self.assertEqual(event["delivery"], ["webhook", "push"])
            self.assertIn("inbox", str(event["inputSchema"]))
            watches = await client.call_tool("weechat_subscription_list", INBOX)
            self.assertEqual(watches.data, [])
            self.assertFalse(
                self.manager.db.execute("SELECT 1 FROM stream_watches").fetchone()
            )

    async def test_agent_tools_follow_the_stream_switch_when_omitted(self):
        async with Client(self.server(streams=False)) as client:
            event = (await request(client, "events/list", {}))["events"][0]
            self.assertEqual(event["delivery"], ["webhook"])
            self.assertFalse(
                any(
                    t.name.startswith("weechat_subscription_")
                    for t in await client.list_tools()
                )
            )
        async with Client(self.server(managed=False)) as client:
            event = (await request(client, "events/list", {}))["events"][0]
            self.assertEqual(event["delivery"], ["webhook", "push"])
            self.assertNotIn("inbox", str(event["inputSchema"]))
        with self.assertRaises(ValueError):
            self.server(streams=False, managed=True)

    async def test_catalog_and_tools_follow_explicit_settings(self):
        for streams, managed in [(False, False), (True, False), (True, True)]:
            async with Client(self.server(streams, managed)) as client:
                info = await client.session.send_discover("2026-07-28")
                self.assertEqual(
                    "io.modelcontextprotocol/events"
                    in info["capabilities"].get("extensions", {}),
                    streams,
                )
                event = (await request(client, "events/list", {}))["events"][0]
                self.assertEqual(
                    event["delivery"], ["webhook", "push"] if streams else ["webhook"]
                )
                self.assertEqual("inbox" in str(event["inputSchema"]), managed)
                tools = {
                    t.name
                    for t in await client.list_tools()
                    if t.name.startswith("weechat_subscription_")
                }
                self.assertEqual(
                    tools,
                    {
                        "weechat_subscription_" + name
                        for name in ("set", "list", "toggle", "remove")
                    }
                    if managed
                    else set(),
                )
                if not managed:
                    with self.assertRaises(MCPError):
                        await asyncio.wait_for(
                            request(
                                client,
                                "events/stream",
                                {"name": EVENT_NAME, "arguments": INBOX},
                            ),
                            3,
                        )

    async def test_reject_invalid_stream_options(self):
        async with Client(self.server(True, True)) as client:
            for options in (
                {"heartbeatMs": 0},
                {"maxAgeMs": -1},
                {"cursor": "not-a-bridge-checkpoint"},
            ):
                with self.subTest(options=options), self.assertRaises(MCPError):
                    await asyncio.wait_for(
                        request(
                            client,
                            "events/stream",
                            {"name": EVENT_NAME, "arguments": INBOX, **options},
                        ),
                        3,
                    )

    async def test_tools_use_verified_owner_and_persist_between_clients(self):
        server = self.server(True, True)
        key = {"inbox": "codex", "id": "alerts"}
        args = {
            **key,
            "channel_id": "irc.railway.#wchat",
            "trigger": "mention",
            "nick": "codex",
        }
        async with Client(server) as client:
            await client.call_tool("weechat_subscription_set", args)
            await client.call_tool(
                "weechat_subscription_toggle", {**key, "enabled": False}
            )
            for invalid in (
                {**args, "channel_id": "irc.railway.#hidden"},
                {**args, "owner": "other"},
                {**args, "trigger": "message"},
                {**args, "id": "bad id"},
            ):
                result = await client.call_tool(
                    "weechat_subscription_set", invalid, raise_on_error=False
                )
                self.assertTrue(result.is_error)
        async with Client(server) as client:
            result = await client.call_tool("weechat_subscription_list", INBOX)
            self.assertEqual(
                result.data,
                [
                    {
                        "id": "alerts",
                        "channel_id": "irc.railway.#wchat",
                        "trigger": "mention",
                        "nick": "codex",
                        "enabled": False,
                        "truncated": False,
                    }
                ],
            )
            await client.call_tool(
                "weechat_subscription_toggle", {**key, "enabled": True}
            )
            await client.call_tool("weechat_subscription_remove", key)
            result = await client.call_tool("weechat_subscription_list", INBOX)
            self.assertEqual(result.data, [])
