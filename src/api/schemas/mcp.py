"""DTOs of the MCP consent and connections API, and the MCP tools' results.

Contract: ``docs/contracts/mcp-connect-contract.md``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

import msgspec

__all__ = [
    "AccountSummary",
    "McpAuthorizationRequestOut",
    "McpClientOut",
    "McpConnectionOut",
    "McpDecisionIn",
    "McpDecisionOut",
    "McpRedirectOut",
]


class McpRedirectOut(msgspec.Struct, kw_only=True):
    """Where the client receives the user after approval."""

    kind: Literal["web", "loopback", "app"]
    host: str
    """The host name for ``web`` and ``loopback``; the URL scheme for ``app``."""


class McpClientOut(msgspec.Struct, kw_only=True):
    """An MCP client as the user should be told about it."""

    name: str | None
    """What the client calls itself. Unverified text: never trust it on its own."""
    verified: bool
    verified_name: str | None
    redirect: McpRedirectOut


class McpAuthorizationRequestOut(msgspec.Struct, kw_only=True):
    """A request waiting for the user's decision."""

    request_id: str
    client: McpClientOut
    scopes: list[str]
    expires_at: datetime


class McpDecisionIn(msgspec.Struct, kw_only=True, forbid_unknown_fields=True):
    """The user's answer to an authorization request."""

    decision: Literal["approve", "deny"]


class McpDecisionOut(msgspec.Struct, kw_only=True):
    """Where to send the browser after the decision."""

    redirect_to: str


class McpConnectionOut(msgspec.Struct, kw_only=True):
    """One connected app."""

    grant_id: UUID
    client: McpClientOut
    scopes: list[str]
    connected_at: datetime
    last_used_at: datetime
    """The last token refresh (about hourly while in use), else when it was connected."""


class AccountSummary(msgspec.Struct, kw_only=True):
    """The result of the ``get_account`` tool."""

    display_name: str | None
    product_id: str
    artists: int
    projects: int
    tracks: int
