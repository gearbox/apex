"""How a Suno song import is answered over HTTP: the one way, shared by the import route (§17) and
by keeping a generated song (§18), so the two answer identically.

A module of its own because the answer maps the upload's refusals, and the studio's route modules
never import the upload service.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import structlog
from litestar import Response
from litestar.openapi.datastructures import ResponseSpec
from litestar.status_codes import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_400_BAD_REQUEST,
    HTTP_413_REQUEST_ENTITY_TOO_LARGE,
    HTTP_422_UNPROCESSABLE_ENTITY,
    HTTP_502_BAD_GATEWAY,
    HTTP_503_SERVICE_UNAVAILABLE,
)

from src.api.responses import error_response
from src.api.schemas.errors import ErrorEnvelope
from src.api.schemas.integrations import SunoSongImportOut
from src.api.services.user_content import (
    UserContentAudioError,
    UserContentError,
    UserContentStorageError,
    UserContentTooLargeError,
    UserContentUnavailableError,
    UserContentValidationError,
)

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.services.suno_import import SunoSongImport

__all__ = ["IMPORT_RESPONSES", "answer_song_import", "user_content_failure"]

logger = structlog.get_logger(__name__)

IMPORT_RESPONSES: Final = {
    200: ResponseSpec(
        data_container=SunoSongImportOut,
        description="The track already has this song: nothing written, Suno not called.",
    ),
    402: ResponseSpec(data_container=ErrorEnvelope, description="suno_insufficient_credits."),
    403: ResponseSpec(
        data_container=ErrorEnvelope,
        description="suno_download_not_allowed or suno_access_not_enabled.",
    ),
    404: ResponseSpec(
        data_container=ErrorEnvelope,
        description="not_found (the track) or suno_song_not_found (or the link is off).",
    ),
    409: ResponseSpec(
        data_container=ErrorEnvelope,
        description=(
            "suno_not_connected, suno_reauth_required, suno_song_not_ready, suno_processing "
            "(Retry-After), suno_download_requires_credit or audio_version_limit_reached."
        ),
    ),
    422: ResponseSpec(
        data_container=ErrorEnvelope,
        description=(
            "suno_song_has_no_lyrics, import_invalid, or one of the upload's audio errors "
            "(audio_format_not_supported, invalid_audio, audio_duration_out_of_range…)."
        ),
    ),
    429: ResponseSpec(
        data_container=ErrorEnvelope,
        description="suno_import_limit or suno_rate_limited (Retry-After).",
    ),
    503: ResponseSpec(
        data_container=ErrorEnvelope, description="suno_unavailable or service_unavailable."
    ),
}


def user_content_failure(error: UserContentError) -> Response[Any]:
    """Map a downloaded-file upload refusal to the storage route's public error shape."""
    match error:
        case UserContentAudioError():
            return error_response(
                error.code, error.message, HTTP_422_UNPROCESSABLE_ENTITY, error.detail
            )
        case UserContentStorageError():
            return error_response(
                "upstream_error", "Storage backend unavailable", HTTP_502_BAD_GATEWAY
            )
        case UserContentUnavailableError():
            return error_response(
                "service_unavailable",
                "Media processing is temporarily unavailable",
                HTTP_503_SERVICE_UNAVAILABLE,
            )
        case UserContentTooLargeError():
            return error_response("file_too_large", str(error), HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        case UserContentValidationError():
            return error_response("validation_error", str(error), HTTP_400_BAD_REQUEST)
        case _:
            return error_response(
                "validation_error", "The file could not be stored", HTTP_400_BAD_REQUEST
            )


async def answer_song_import(
    importing: AbstractAsyncContextManager[SunoSongImport], session: AsyncSession
) -> Response[SunoSongImportOut]:
    """Run an import, committing inside its block (a failed commit deletes what was uploaded):
    ``201`` for a new audio version, ``200`` for a replay, and the upload's refusals as the
    upload route answers them (nothing committed)."""
    try:
        async with importing as result:
            await session.commit()
    except UserContentError as exc:
        # The upload refused the file; nothing may be committed.
        await session.rollback()
        logger.warning("suno_import.upload_refused", error=type(exc).__name__)
        return user_content_failure(exc)
    return Response(
        content=result.out,
        status_code=HTTP_201_CREATED if result.created else HTTP_200_OK,
    )
