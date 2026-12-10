"""Suno's shared status and machine-code refusal rules."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Final

from src.integrations.suno.errors import (
    DEFAULT_RATE_LIMIT_RETRY_AFTER_S,
    SunoAccessNotEnabled,
    SunoDownloadNotAllowed,
    SunoError,
    SunoFeatureNotOnPlan,
    SunoIdempotencyConflict,
    SunoInsufficientCredits,
    SunoInsufficientScope,
    SunoRateLimited,
    SunoRequestRefused,
    SunoSongNotFound,
    SunoUnauthorized,
    SunoUnavailable,
    SunoVoiceNotFound,
)

__all__ = ["SunoOperation", "classify"]


class SunoOperation(StrEnum):
    """Which Suno operation was refused; status meanings vary by endpoint."""

    LIBRARY = "library"
    SONG = "song"
    ALIGNMENT = "alignment"
    ANALYSIS = "analysis"
    DOWNLOAD = "download"
    CREATE = "create"
    ACCOUNT = "account"
    VOICES = "voices"


_RATE_LIMIT_MARKERS: Final = frozenset({"rate_limited", "quota_exceeded", "daily_limit_exceeded"})
_CREDIT_MARKERS: Final = frozenset({"insufficient_credits", "quota_exhausted"})
_SCOPE_MARKERS: Final = frozenset({"insufficient_scope"})
_NOT_FOUND_MARKERS: Final = frozenset({"not_found", "invalid_asset"})
_DOWNLOAD_REFUSED_MARKERS: Final = frozenset(
    {"plan_required", "no_permission", "feature_not_on_plan", "forbidden"}
)
_PLAN_MARKERS: Final = frozenset({"plan_required", "feature_not_on_plan"})
_MAX_RETRY_AFTER_S: Final = 86_400
_SUNO_CODE: Final = re.compile(r"\A[a-z][a-z0-9_]{0,39}\Z")
_ACCOUNT_READS: Final = frozenset(
    {SunoOperation.LIBRARY, SunoOperation.ACCOUNT, SunoOperation.VOICES}
)


def classify(
    status: int,
    *,
    code: str | None,
    reason: str | None,
    retry_after: str | None,
    operation: SunoOperation,
    sent_voice: bool = False,
) -> SunoError:
    """Map a response's status and safe machine fields to the public Suno error family."""
    code = code if code and _SUNO_CODE.fullmatch(code) else None
    reason = reason if reason and _SUNO_CODE.fullmatch(reason) else None
    markers = {value for value in (code, reason) if value}

    if status == 401:
        return SunoUnauthorized()
    if status == 403 and markers & _SCOPE_MARKERS:
        return SunoInsufficientScope()
    if status == 429 or markers & _RATE_LIMIT_MARKERS:
        return SunoRateLimited(retry_after=_retry_after(retry_after))
    if status >= 500:
        return SunoUnavailable()
    if status == 402 or markers & _CREDIT_MARKERS:
        return SunoInsufficientCredits()
    if operation is SunoOperation.CREATE:
        return _creation_refusal(status, code, markers, sent_voice=sent_voice)
    if status == 403:
        if operation in _ACCOUNT_READS:
            return SunoAccessNotEnabled()
        if operation is SunoOperation.DOWNLOAD and markers & _DOWNLOAD_REFUSED_MARKERS:
            return SunoDownloadNotAllowed()
        return SunoUnavailable()
    if operation not in _ACCOUNT_READS and (status == 404 or markers & _NOT_FOUND_MARKERS):
        return SunoSongNotFound()
    return SunoUnavailable()


def _creation_refusal(
    status: int, code: str | None, markers: set[str], *, sent_voice: bool
) -> SunoError:
    if status == 409:
        return SunoIdempotencyConflict()
    if status == 403 and markers & _PLAN_MARKERS:
        return SunoFeatureNotOnPlan()
    if status == 404:
        return SunoVoiceNotFound() if sent_voice else SunoUnavailable()
    if status in (400, 403, 422):
        return SunoRequestRefused(code)
    return SunoUnavailable()


def _retry_after(header: str | None) -> int:
    if header is None:
        return DEFAULT_RATE_LIMIT_RETRY_AFTER_S
    value = header.strip()
    if value.isascii() and value.isdigit():
        seconds = int(value)
    else:
        try:
            moment = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return DEFAULT_RATE_LIMIT_RETRY_AFTER_S
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        seconds = int((moment - datetime.now(UTC)).total_seconds())
    return min(max(seconds, 1), _MAX_RETRY_AFTER_S)
