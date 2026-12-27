"""User profile schemas using msgspec."""

from __future__ import annotations

from datetime import date, datetime

import msgspec

from src.core.enums import SupportedLocale

# -----------------------------------------------------------------------------
# Request schemas
# -----------------------------------------------------------------------------


class UpdateProfileRequest(msgspec.Struct, kw_only=True, forbid_unknown_fields=True):
    """Update user profile request.

    All fields are optional - only provided fields are updated. ``email`` is refused, not
    ignored: see ``User.email``.
    """

    display_name: str | None = None
    locale: SupportedLocale | None = None
    age_confirmed: bool | None = None
    date_of_birth: date | None = None


class ChangePasswordRequest(msgspec.Struct, kw_only=True):
    """Change password request."""

    current_password: str
    new_password: str


# -----------------------------------------------------------------------------
# Response schemas
# -----------------------------------------------------------------------------


class UserProfileResponse(msgspec.Struct, kw_only=True):
    """User profile response."""

    id: str
    email: str
    display_name: str | None
    subscription_tier: str
    locale: str
    role: str
    is_active: bool
    created_at: datetime
    updated_at: datetime
    age_verified: bool
    email_verified: bool
    """Whether the email address has been verified (``email_verified_at`` is set)."""
    has_password: bool
    """False for OAuth-only accounts (and after an OAuth claim) — offer "Set a password"."""
    age_verified_at: datetime | None = None
    date_of_birth: date | None = None


class UserStatsResponse(msgspec.Struct, kw_only=True):
    """User statistics response."""

    total_jobs: int
    completed_jobs: int
    failed_jobs: int
    total_outputs: int
    total_uploads: int
    storage_used_bytes: int


class DeleteAccountResponse(msgspec.Struct, kw_only=True):
    """Account deletion response."""

    message: str
    deactivated_at: datetime
