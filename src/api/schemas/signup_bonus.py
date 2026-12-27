"""Sign-up bonus API schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Final

import msgspec

# Typo guards: a slipped zero must not hand out a month of budget.
MAX_BONUS_TOKENS: Final = 10_000
MAX_DAILY_LIMIT: Final = 10_000


class PublicSignupBonusResponse(msgspec.Struct, frozen=True, kw_only=True):
    """The bonus a new user gets now for verifying an email address."""

    tokens: int
    """0: no bonus. The amount is fixed when the email is verified, not at registration."""


class PatchSignupBonusRequest(msgspec.Struct, forbid_unknown_fields=True, kw_only=True):
    """Change the bonus of the current product. A field left out keeps its value."""

    tokens: Annotated[int, msgspec.Meta(ge=0, le=MAX_BONUS_TOKENS)] | None = None
    """0 turns the bonus off."""
    daily_limit: Annotated[int, msgspec.Meta(ge=1, le=MAX_DAILY_LIMIT)] | None = None


class SignupBonusResponse(msgspec.Struct, frozen=True, kw_only=True):
    """The bonus setting of the current product and what it has cost so far."""

    tokens: int
    daily_limit: int
    """Of the bonuses earned in the last 24 hours, how many are paid immediately; the rest are held."""
    updated_at: datetime | None
    granted_last_24h: int
    """Earned in the last 24 hours and paid: what ``daily_limit`` counts."""
    granted_total: int
    granted_tokens_total: int
    held: int
    """Bonuses that wait for ``POST /release``."""


class ReleaseSignupBonusesResponse(msgspec.Struct, frozen=True, kw_only=True):
    """Result of releasing one batch of held bonuses."""

    released: int
    held: int
    """Still waiting: call again until it is 0."""
