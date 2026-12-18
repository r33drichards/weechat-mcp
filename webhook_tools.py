# SPDX-License-Identifier: GPL-3.0-or-later
"""Agent self-subscription tools for the operator-configured webhook callback.

The callback URL and signing secret come from operator environment
(MCP_WEBHOOK_CALLBACK_URL / MCP_WEBHOOK_SECRET), never from the caller, and
are never returned by these tools. An agent can therefore manage its own
wake rules (channel, trigger, sender allowlist, Jev preference) without
holding the credential that authenticates deliveries to its receiver.
Subscriptions created here auto-renew server-side; remove them explicitly
to stop delivery.
"""

import asyncio
from contextlib import contextmanager
from typing import Literal

from mcp_events import EventError


def webhook_callback_settings(env):
    """Both variables or neither; invalid configuration fails startup."""
    url = env.get("MCP_WEBHOOK_CALLBACK_URL", "")
    secret = env.get("MCP_WEBHOOK_SECRET", "")
    if not url and not secret:
        return None
    if not url or not secret:
        raise ValueError(
            "MCP_WEBHOOK_CALLBACK_URL and MCP_WEBHOOK_SECRET must be set together"
        )
    from event_webhooks import WebhookError, validate_secret, validate_url

    try:
        url = validate_url(url)
        validate_secret(secret)
    except WebhookError:
        raise ValueError(
            "Invalid MCP_WEBHOOK_CALLBACK_URL or MCP_WEBHOOK_SECRET"
        ) from None
    return url, secret


def _arguments(
    channel_id, trigger, nick, sender_nicks, jev_preference, jev_history_limit
):
    args = {"channel_id": channel_id, "trigger": trigger}
    if nick is not None:
        args["nick"] = nick
    if sender_nicks is not None:
        args["sender_nicks"] = sender_nicks
    if jev_preference is not None:
        jev = {"preference": jev_preference}
        if jev_history_limit is not None:
            jev["history_limit"] = jev_history_limit
        args["jev"] = jev
    elif jev_history_limit is not None:
        raise EventError(-32602, "jev_history_limit requires jev_preference")
    return args


def install_webhook_tools(server, manager, principal, url, secret):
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
            raise ToolError("Webhook subscription request failed") from None

    @server.tool(name="weechat_webhook_subscription_set")
    async def set_webhook_subscription(
        channel_id: str,
        trigger: Literal["message", "mention"],
        nick: str | None = None,
        sender_nicks: list[str] | None = None,
        jev_preference: str | None = None,
        jev_history_limit: int | None = None,
    ) -> dict:
        """Subscribe your own wake webhook to an exposed IRC channel, or refresh the identical rule. trigger=message wakes on every incoming message; trigger=mention (with nick) wakes only on whole-nick mentions. sender_nicks optionally restricts senders. jev_preference optionally adds a Jev send/drop relevance filter (trigger=message only, operator-enabled). Rules auto-renew until removed; changing a rule creates a new subscription, so remove the old one. The callback URL and secret are operator-configured and never exposed."""
        args = _arguments(
            channel_id, trigger, nick, sender_nicks, jev_preference, jev_history_limit
        )
        with authenticated_owner() as owner:
            return await manager.webhook_subscribe(owner, args, url, secret)

    @server.tool(name="weechat_webhook_subscription_list")
    async def list_webhook_subscriptions() -> list[dict]:
        """List your own webhook wake subscriptions on the operator callback, with their channel/trigger/sender/Jev rules and refresh times. Auto-renewing rules stay until removed."""
        with authenticated_owner() as owner:
            return manager.webhook_list(owner, url)

    @server.tool(name="weechat_webhook_subscription_remove")
    async def remove_webhook_subscription(
        id: str | None = None,
        channel_id: str | None = None,
        trigger: Literal["message", "mention"] | None = None,
        nick: str | None = None,
        sender_nicks: list[str] | None = None,
        jev_preference: str | None = None,
        jev_history_limit: int | None = None,
    ) -> dict:
        """Remove one of your webhook wake subscriptions, by id from weechat_webhook_subscription_list or by its exact channel/trigger/nick/sender_nicks/Jev rule. Removal stops delivery and auto-renewal."""
        if id is not None and channel_id is not None:
            raise ToolError("Provide either id or the exact rule, not both")
        arguments = None
        if id is None:
            if channel_id is None or trigger is None:
                raise ToolError("Provide id, or channel_id and trigger")
            try:
                arguments = _arguments(
                    channel_id,
                    trigger,
                    nick,
                    sender_nicks,
                    jev_preference,
                    jev_history_limit,
                )
            except EventError as error:
                raise ToolError(error.message) from None
        with authenticated_owner() as owner:
            return await manager.webhook_unsubscribe(
                owner, url, ident=id, arguments=arguments
            )
