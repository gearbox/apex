"""The Suno error family (SL-8).

One handler renders any :class:`SunoError`: a stable ``code``, an HTTP status, a static message and,
for some, a structured ``detail`` or a ``Retry-After``. **Messages are static and no error carries
anything Suno sent**: no response text, no id, no title and no URL, so nothing can leak into a log
or a response body through an exception.

The adapter raises the ones that describe Suno's own answers. The import flow
(``src/api/services/suno_import.py``) raises the ones that describe what Apex cannot do with an
answer; they are the same family because the client resolves them the same way.
"""

from __future__ import annotations

from src.core.external_providers import (
    ExternalProviderError,
    ProviderInvalidGrantError,
    ProviderScopeInsufficientError,
    ProviderUnauthorizedError,
)

__all__ = [
    "InvalidSunoCursor",
    "SunoAccessNotEnabled",
    "SunoCoverUnavailable",
    "SunoDownloadNotAllowed",
    "SunoDownloadRequiresCredit",
    "SunoError",
    "SunoFeatureNotOnPlan",
    "SunoIdempotencyConflict",
    "SunoImportLimit",
    "SunoInsufficientCredits",
    "SunoInsufficientScope",
    "SunoInvalidGrant",
    "SunoProcessing",
    "SunoRateLimited",
    "SunoRequestRefused",
    "SunoSongHasNoLyrics",
    "SunoSongNotFound",
    "SunoSongNotReady",
    "SunoTimingProcessing",
    "SunoTimingUnavailable",
    "SunoTimingUnmatched",
    "SunoUnauthorized",
    "SunoUnavailable",
    "SunoVoiceNotFound",
]

PROCESSING_RETRY_AFTER_S = 10
TIMING_RETRY_AFTER_S = 30
IMPORT_LIMIT_RETRY_AFTER_S = 3600
DEFAULT_RATE_LIMIT_RETRY_AFTER_S = 60
CONFIRM_CREDIT_FIELD = "confirm_download_credit"
DOWNLOAD_CREDITS_FIELD = "download_credits_remaining"


class SunoError(ExternalProviderError):
    """Base of every Suno failure."""

    code = "suno_unavailable"
    status_code = 503
    message = "Suno is not available right now; try again later."


class SunoUnavailable(SunoError):
    """A 5xx, a transport failure, a timeout, or an answer that is not the shape we know."""


class SunoUnauthorized(SunoError, ProviderUnauthorizedError):
    """Suno refused the access token (401).

    Never rendered: the account service refreshes once, retries once and turns a second refusal into
    ``suno_reauth_required``.
    """


class SunoInsufficientScope(SunoError, ProviderScopeInsufficientError):
    """The grant needs reconnecting; translated by the account service."""

    code = "suno_reauth_required"
    status_code = 409
    message = "Connect your Suno account again."


class SunoInvalidGrant(SunoError, ProviderInvalidGrantError):
    """Suno refused the refresh token (``invalid_grant``).

    Never rendered: the account service stores ``reauth_required`` and raises
    ``suno_reauth_required``.
    """


class SunoSongNotFound(SunoError):
    code = "suno_song_not_found"
    status_code = 404
    message = "Suno song not found."


class SunoDownloadNotAllowed(SunoError):
    code = "suno_download_not_allowed"
    status_code = 403
    message = "This Suno account may not download this song."


class SunoAccessNotEnabled(SunoError):
    code = "suno_access_not_enabled"
    status_code = 403
    message = "Suno has not enabled this account for connected apps."


class SunoInsufficientCredits(SunoError):
    code = "suno_insufficient_credits"
    status_code = 402
    message = "The Suno account has no download credits left."


class SunoRateLimited(SunoError):
    code = "suno_rate_limited"
    status_code = 429
    message = "Suno is limiting requests; try again later."


# --- generation --------------------------------------------------------------------------------
#
# Raised only by a creation, which only the generation worker makes: it stores the ``code`` as the
# generation's ``error_code``. Two codes of ``SunoGenerationErrorCode`` have no class yet,
# ``suno_model_not_allowed`` and ``suno_voice_not_ready``: Suno answers both with a ``400`` whose
# machine code has not been recorded, so until a fixture shows it such an answer is
# ``suno_request_refused``.


class SunoFeatureNotOnPlan(SunoError):
    code = "suno_feature_not_on_plan"
    status_code = 403
    message = "The Suno plan does not include a feature this request uses."


class SunoVoiceNotFound(SunoError):
    code = "suno_voice_not_found"
    status_code = 404
    message = "Suno does not know that voice."


class SunoRequestRefused(SunoError):
    """A refusal Apex has no more specific name for. ``detail.suno_code`` carries Suno's machine
    code when it looks like one (the adapter checks)."""

    code = "suno_request_refused"
    status_code = 422
    message = "Suno refused the request."

    def __init__(self, suno_code: str | None = None) -> None:
        super().__init__(detail=None if suno_code is None else {"suno_code": suno_code})
        self.suno_code = suno_code


class SunoIdempotencyConflict(SunoError):
    """Suno says the idempotency key was already used with other input. The request body is frozen
    when a generation is accepted (SG-10), so this is a bug of Apex, and is reported as one."""

    code = "internal_error"
    status_code = 500
    message = "Suno refused a repeated request."


# --- the import flow ---------------------------------------------------------------------------


class SunoSongNotReady(SunoError):
    code = "suno_song_not_ready"
    status_code = 409
    message = "Suno has not finished this song yet."


class SunoSongHasNoLyrics(SunoError):
    code = "suno_song_has_no_lyrics"
    status_code = 422
    message = "This song has no lyrics; import it without them."


class SunoDownloadRequiresCredit(SunoError):
    """Downloading would spend one of the user's Suno download credits: ask, then send the same
    request again with ``detail.confirm_field`` set to ``true``. ``detail`` also carries
    ``download_credits_remaining`` when Suno said how many are left."""

    code = "suno_download_requires_credit"
    status_code = 409
    message = "Downloading this song spends a Suno download credit; confirm to continue."

    def __init__(self, download_credits_remaining: int | None = None) -> None:
        detail: dict[str, object] = {"confirm_field": CONFIRM_CREDIT_FIELD}
        if download_credits_remaining is not None:
            detail[DOWNLOAD_CREDITS_FIELD] = download_credits_remaining
        super().__init__(detail=detail)


class SunoProcessing(SunoError):
    code = "suno_processing"
    status_code = 409
    message = "Suno is preparing the file; send the same request again."

    def __init__(self) -> None:
        super().__init__(retry_after=PROCESSING_RETRY_AFTER_S)


class SunoImportLimit(SunoError):
    code = "suno_import_limit"
    status_code = 429
    message = "Too many Suno imports were made recently; try again later."

    def __init__(self) -> None:
        super().__init__(retry_after=IMPORT_LIMIT_RETRY_AFTER_S)


class SunoCoverUnavailable(SunoError):
    """The Suno song has no cover image (RK-24)."""

    code = "suno_cover_unavailable"
    status_code = 422
    message = "The Suno song has no cover image."


class SunoTimingProcessing(SunoError):
    code = "suno_timing_processing"
    status_code = 409
    message = "Suno is still working out the timing of this song."

    def __init__(self) -> None:
        super().__init__(retry_after=TIMING_RETRY_AFTER_S)


class SunoTimingUnavailable(SunoError):
    code = "suno_timing_unavailable"
    status_code = 422
    message = "Suno has no timing for this song."


class SunoTimingUnmatched(SunoError):
    """Suno's timing places none of the linked lyric lines, so there is no timeline to save."""

    code = "suno_timing_unmatched"
    status_code = 422
    message = "Suno's timing does not time any of these lyric lines."


class InvalidSunoCursor(SunoError):
    """The library cursor is not one this API issued."""

    code = "invalid_cursor"
    status_code = 400
    message = "Invalid pagination cursor."
