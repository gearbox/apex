"""Public error mapping for downloaded media refused by the storage upload path."""

from __future__ import annotations

import pytest

from src.api.routes.suno_import_response import user_content_failure
from src.api.services.media_ingest.errors import AudioCode
from src.api.services.user_content import (
    UserContentAudioError,
    UserContentError,
    UserContentStorageError,
    UserContentTooLargeError,
    UserContentUnavailableError,
    UserContentValidationError,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("error", "status", "code", "message"),
    [
        (
            UserContentAudioError(AudioCode.INVALID, "The audio is not valid", {"duration_ms": 0}),
            422,
            "invalid_audio",
            "The audio is not valid",
        ),
        (
            UserContentUnavailableError("processor details stay private"),
            503,
            "service_unavailable",
            "Media processing is temporarily unavailable",
        ),
        (
            UserContentTooLargeError("Input image exceeds maximum pixel count"),
            413,
            "file_too_large",
            "Input image exceeds maximum pixel count",
        ),
        (
            UserContentValidationError("Image is not decodable"),
            400,
            "validation_error",
            "Image is not decodable",
        ),
        (
            UserContentStorageError("Storage backend exception details stay private"),
            502,
            "upstream_error",
            "Storage backend unavailable",
        ),
        (
            UserContentError("Unexpected upload refusal"),
            400,
            "validation_error",
            "The file could not be stored",
        ),
    ],
    ids=["audio", "unavailable", "too-large", "validation", "storage", "fallback"],
)
def test_user_content_failure_matches_upload_error_contract(
    error: UserContentError, status: int, code: str, message: str
) -> None:
    response = user_content_failure(error)

    assert response.status_code == status
    assert response.content.error == code
    assert response.content.message == message
