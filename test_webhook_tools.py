# SPDX-License-Identifier: GPL-3.0-or-later
import base64
import copy
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from mcp_events import EventManager
from webhook_tools import webhook_callback_settings

SECRET = "whsec_" + base64.b64encode(b"test-webhook-secret-32-bytes!!").decode()
CALLBACK = "https://receiver.example/mcp-events/webhook"
CHANNEL = "irc.test.#one"


class Backend:
    def __init__(self):
        self.snapshots: dict[str, dict[str, Any]] = {
            CHANNEL: {"epoch": "epoch1", "lines": [], "own_nick": "dot"}
        }

    async def request(self, operation, **params):
        channel = unquote(params["uri"].removeprefix("weechat://buffer/"))
        if channel not in self.snapshots:
            raise ValueError("scope revoked")
        return copy.deepcopy(self.snapshots[channel])


class Sender:
    def __init__(self):
        self.requests = []

    async def post(self, url, body, headers):
        self.requests.append((url, body, headers))
        event = json.loads(body)
        if event.get("type") == "verification":
            return 200, json.dumps({"challenge": event["challenge"]}).encode()
        return 204, b""


class WebhookToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.backend, self.sender = Backend(), Sender()
        self.now = 1700000000.0
        self.manager = EventManager(
            str(Path(self.directory.name) / "events.db"),
            self.backend,
            lambda owner: owner == "owner",
            sender=self.sender,
            clock=lambda: self.now,
            webhook_callback_url=CALLBACK,
        )

    async def asyncTearDown(self):
        await self.manager.close()
        self.directory.cleanup()

    async def test_set_list_remove_without_exposing_secret_or_url(self):
        args = {"channel_id": CHANNEL, "trigger": "mention", "nick": "codex"}
        result = await self.manager.webhook_subscribe("owner", args, CALLBACK, SECRET)
        self.assertTrue(result["autoRenew"])
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertNotIn(CALLBACK, json.dumps(result))
        listed = self.manager.webhook_list("owner", CALLBACK)
        self.assertEqual([item["id"] for item in listed], [result["id"]])
        self.assertEqual(listed[0]["nick"], "codex")
        self.assertNotIn(SECRET, json.dumps(listed))
        removed = await self.manager.webhook_unsubscribe(
            "owner", CALLBACK, ident=result["id"]
        )
        self.assertTrue(removed["removed"])
        self.assertEqual(self.manager.webhook_list("owner", CALLBACK), [])

    async def test_remove_by_exact_arguments_and_callback_isolation(self):
        args = {"channel_id": CHANNEL, "trigger": "message"}
        await self.manager.webhook_subscribe("owner", args, CALLBACK, SECRET)
        # A different callback cannot see or remove this subscription.
        other = "https://other.example/hook"
        self.assertEqual(self.manager.webhook_list("owner", other), [])
        kept = await self.manager.webhook_unsubscribe("owner", other, arguments=args)
        self.assertFalse(kept["removed"])
        removed = await self.manager.webhook_unsubscribe(
            "owner", CALLBACK, arguments=args
        )
        self.assertTrue(removed["removed"])

    async def test_operator_callback_auto_renews_others_stay_finite(self):
        args = {"channel_id": CHANNEL, "trigger": "message"}
        await self.manager.webhook_subscribe("owner", args, CALLBACK, SECRET)
        other_args = {"channel_id": CHANNEL, "trigger": "mention", "nick": "dot"}
        await self.manager.subscribe(
            "owner",
            {
                "name": "message.created",
                "arguments": other_args,
                "delivery": {
                    "mode": "webhook",
                    "url": "https://other.example/hook",
                    "secret": SECRET,
                },
                "ttlMs": 86400000,
            },
        )
        self.now += 80000  # inside the renew window, before either expiry
        await self.manager.deliver_once()
        expiries = {
            row["url"]: row["expires"]
            for row in self.manager.db.execute("SELECT url, expires FROM subscriptions")
        }
        self.assertEqual(expiries[CALLBACK], self.now + 86400)
        self.assertEqual(expiries["https://other.example/hook"], 1700000000.0 + 86400)

    async def test_suspended_operator_subscription_not_renewed(self):
        args = {"channel_id": CHANNEL, "trigger": "message"}
        result = await self.manager.webhook_subscribe("owner", args, CALLBACK, SECRET)
        with self.manager.db:
            self.manager.db.execute(
                "UPDATE subscriptions SET suspended=1 WHERE id=?", (result["id"],)
            )
        self.now += 80000
        await self.manager.deliver_once()
        expires = self.manager.db.execute(
            "SELECT expires FROM subscriptions WHERE id=?", (result["id"],)
        ).fetchone()[0]
        self.assertEqual(expires, 1700000000.0 + 86400)

    def test_env_settings_both_or_neither_and_validated(self):
        self.assertIsNone(webhook_callback_settings({}))
        with self.assertRaises(ValueError):
            webhook_callback_settings({"MCP_WEBHOOK_CALLBACK_URL": CALLBACK})
        with self.assertRaises(ValueError):
            webhook_callback_settings(
                {
                    "MCP_WEBHOOK_CALLBACK_URL": "http://x.example",
                    "MCP_WEBHOOK_SECRET": SECRET,
                }
            )
        self.assertEqual(
            webhook_callback_settings(
                {"MCP_WEBHOOK_CALLBACK_URL": CALLBACK, "MCP_WEBHOOK_SECRET": SECRET}
            ),
            (CALLBACK, SECRET),
        )


if __name__ == "__main__":
    unittest.main()
