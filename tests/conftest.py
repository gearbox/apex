"""Fixtures every test tree shares: the environment scrub, the media ingest writer and the
stand-in for MCP grant revocation."""

import os
from collections.abc import Generator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

# Point every Settings() / init_services() at hermetic, past-dated legal
# documents so app startup never depends on the real legal/ calendar or text.
# The real directory is validated in tests/unit/test_legal_real_documents.py.
os.environ.setdefault("LEGAL_DOCUMENTS_DIR", str(Path(__file__).parent / "fixtures" / "legal"))

from src.api.services.media_ingest import MediaIngestService
from tests.audio_support import audio_files  # noqa: F401 - session fixture of the audio tests
from tests.env_isolation import scrub_compose_forwarded_env
from tests.media_ingest_support import make_media_ingestor


@pytest.fixture(autouse=True)
def _no_compose_forwarded_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test sees the developer's studio / LLM settings (see tests/env_isolation.py)."""
    scrub_compose_forwarded_env(monkeypatch)


@pytest.fixture
def no_mcp_grants() -> Generator[AsyncMock]:
    """For tests that run ``terminate_all`` over a mocked session: the user has no MCP grants.

    The revocation itself is proven against PostgreSQL in
    ``tests/integration/test_mcp_oauth_repository.py``.
    """
    with patch(
        "src.api.services.session_termination.revoke_user_mcp_grants",
        new=AsyncMock(return_value=0),
    ) as revoke:
        yield revoke


@pytest.fixture
def media_ingestor() -> MediaIngestService:
    return make_media_ingestor()
