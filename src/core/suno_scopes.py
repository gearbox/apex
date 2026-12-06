"""The Suno OAuth scope that lets Apex spend the user's Suno credits (SG-8).

It is requested **incrementally**: only ``POST /v1/integrations/suno/authorize`` with
``generate: true`` asks for it, so a user who only imports never grants spending. Kept here
because the settings (which check ``SUNO_GENERATE_SCOPES``), the connect flow and both sides of
generation need the same name.
"""

from __future__ import annotations

from typing import Final

__all__ = ["SUNO_LINK_REQUIRED_SCOPES", "SUNO_PROFILE_SCOPE", "SUNO_SPEND_SCOPE"]

SUNO_PROFILE_SCOPE: Final = "profile:read"
SUNO_LINK_REQUIRED_SCOPES: Final = frozenset({"library:read", "download", SUNO_PROFILE_SCOPE})
"""Scopes required for a usable Suno link."""
SUNO_SPEND_SCOPE: Final = "credits:spend"
