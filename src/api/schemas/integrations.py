"""Request and response schemas of ``/v1/integrations/suno`` (see studio-contract §17)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

import msgspec

from src.core.enums import ExternalLinkStatus

__all__ = ["SunoAuthorizeOut", "SunoAuthorizeRequest", "SunoConnectionOut"]


class SunoAuthorizeRequest(msgspec.Struct, kw_only=True, forbid_unknown_fields=True):
    """Start connecting a Suno account."""

    return_to: Annotated[str, msgspec.Meta(max_length=512)] | None = None
    """A same-origin path of the app to come back to; ``/studio/integrations`` when omitted."""


class SunoAuthorizeOut(msgspec.Struct, kw_only=True):
    authorization_url: str
    """Navigate the browser here (top-level). Single use, and short-lived."""


class SunoConnectionOut(msgspec.Struct, kw_only=True):
    """The caller's Suno connection. Never a token, and never the Suno account's name or handle."""

    connected: bool
    """Whether a link exists. With ``status = "reauth_required"`` it exists but no longer works:
    the user connects again."""
    status: ExternalLinkStatus | None
    scopes: str | None
    """The granted scopes, as Suno returned them."""
    connected_at: datetime | None
