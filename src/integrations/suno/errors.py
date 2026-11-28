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

from typing import ClassVar

from src.core.external_oauth import ProviderInvalidGrantError, ProviderUnauthorizedError

__all__ = [
    "InvalidSunoCursor",
    "SunoAccessNotEnabled",
    "SunoDownloadNotAllowed",
    "SunoDownloadRequiresCredit",
    "SunoError",
    "SunoImportLimit",
    "SunoInsufficientCredits",
    "SunoInvalidGrant",
    "SunoProcessing",
    "SunoRateLimited",
    "SunoSongHasNoLyrics",
    "SunoSongNotFound",
    "SunoSongNotReady",
    "SunoTimingProcessing",
    "SunoTimingUnavailable",
    "SunoUnauthorized",
    "SunoUnavailable",
]

PROCESSING_RETRY_AFTER_S = 10
TIMING_RETRY_AFTER_S = 30
IMPORT_LIMIT_RETRY_AFTER_S = 3600
DEFAULT_RATE_LIMIT_RETRY_AFTER_S = 60
CONFIRM_CREDIT_FIELD = "confirm_download_credit"


class SunoError(Exception):
    """Base of every Suno failure."""

    code: ClassVar[str] = "suno_unavailable"
    status_code: ClassVar[int] = 503
    message: ClassVar[str] = "Suno is not available right now; try again later."

    def __init__(
        self, *, detail: dict[str, object] | None = None, retry_after: int | None = None
    ) -> None:
        super().__init__(self.code)
        self.detail = detail
        self.retry_after = retry_after
        """Seconds for the ``Retry-After`` header; ``None`` sends none."""


class SunoUnavailable(SunoError):
    """A 5xx, a transport failure, a timeout, or an answer that is not the shape we know."""


class SunoUnauthorized(SunoError, ProviderUnauthorizedError):
    """Suno refused the access token (401).

    Never rendered: the account service refreshes once, retries once and turns a second refusal into
    ``suno_reauth_required``.
    """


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
    request again with ``detail.confirm_field`` set to ``true``."""

    code = "suno_download_requires_credit"
    status_code = 409
    message = "Downloading this song spends a Suno download credit; confirm to continue."

    def __init__(self) -> None:
        super().__init__(detail={"confirm_field": CONFIRM_CREDIT_FIELD})


class SunoProcessing(SunoError):
    code = "suno_processing"
    status_code = 409
    message = "Suno is preparing the file; send the same request again."

    def __init__(self) -> None:
        super().__init__(retry_after=PROCESSING_RETRY_AFTER_S)


class SunoImportLimit(SunoError):
    code = "suno_import_limit"
    status_code = 429
    message = "Too many songs were imported recently; try again later."

    def __init__(self) -> None:
        super().__init__(retry_after=IMPORT_LIMIT_RETRY_AFTER_S)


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


class InvalidSunoCursor(SunoError):
    """The library cursor is not one this API issued."""

    code = "invalid_cursor"
    status_code = 400
    message = "Invalid pagination cursor."
