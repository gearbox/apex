"""Keeps tests independent of settings forwarded by the development Compose environment.

``Settings(_env_file=None)`` skips the file but not the process environment, so a test run inside
the dev container could otherwise build ``Settings`` from the developer's credentials, URLs, and
feature switches. The root ``tests/conftest.py`` removes forwarded names before collection and
before every test; a test that needs one sets it with ``monkeypatch.setenv``.
"""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

# Every ``STUDIO_*`` / ``LLM_*`` / ``SUNO_*`` / ``EXTERNAL_TOKEN_*`` / ``MCP_*`` /
# ``API_PUBLIC_URL_*`` name a compose file forwards
# (tests/unit/test_env_isolation.py holds it to that). All of them are removed together: removing the registry but not a kill switch
# that requires it makes ``Settings`` refuse to start.
COMPOSE_FORWARDED_ENV: tuple[str, ...] = (
    "STUDIO_ENABLED",
    "STUDIO_RUNS_ENABLED",
    "STUDIO_CHAT_ENABLED",
    "LLM_MODELS",
    "LLM_DEFAULT_MODEL",
    "STUDIO_LLM_MODEL_BY_KIND",
    "STUDIO_CHAT_MODEL",
    "STUDIO_CHAT_MODEL_BY_PRODUCT",
    "STUDIO_MEMORY_DRAFT_MODEL",
    # The Suno link, which needs the studio switched on (and its token key ring).
    "SUNO_LINK_ENABLED",
    "SUNO_CLIENT_ID",
    "SUNO_CLIENT_SECRET",
    "SUNO_REDIRECT_URI",
    "SUNO_DOWNLOAD_HOST_SUFFIXES",
    "SUNO_DOWNLOAD_FORMAT",
    "SUNO_HTTP_TIMEOUT_SECONDS",
    "SUNO_IMPORTS_PER_USER_PER_HOUR",
    "SUNO_AUTH_SERVER_METADATA_URL",
    "SUNO_RESOURCE",
    "SUNO_API_BASE_URL",
    "SUNO_MCP_URL",
    "SUNO_SCOPES",
    "SUNO_GENERATION_ENABLED",
    "SUNO_GENERATE_SCOPES",
    "SUNO_GENERATIONS_PER_USER_PER_HOUR",
    "SUNO_GENERATIONS_ACTIVE_PER_USER",
    "SUNO_GENERATION_WORKER_IN_PROCESS",
    "SUNO_GENERATION_POLL_INTERVAL_SECONDS",
    "SUNO_GENERATION_BATCH_SIZE",
    "SUNO_GENERATION_SUBMIT_DEADLINE_SECONDS",
    "SUNO_GENERATION_DEADLINE_SECONDS",
    "EXTERNAL_TOKEN_KEYS",
    "EXTERNAL_TOKEN_ACTIVE_KEY",
    # Studio shot takes (S4b): the queue limits and the submitter worker.
    "STUDIO_TAKES_IN_FLIGHT_PER_USER",
    "STUDIO_TAKES_QUEUED_PER_USER",
    "STUDIO_TAKES_PER_SHOT",
    "STUDIO_TAKE_SUBMIT_INTERVAL_SECONDS",
    "STUDIO_TAKE_SUBMIT_BATCH",
    "STUDIO_TAKE_WORKER_IN_PROCESS",
    "STUDIO_TAKE_QUEUE_DEADLINE_SECONDS",
    "STUDIO_TAKE_LEASE_SECONDS",
    # Studio final cut: price, limits and the assembler.
    "STUDIO_FINAL_CUT_PRICE_TOKENS",
    "STUDIO_FINAL_CUTS_IN_FLIGHT_PER_USER",
    "STUDIO_FINAL_CUTS_PER_AUDIO",
    "STUDIO_FINAL_CUT_MAX_MB",
    "STUDIO_FINAL_CUT_DEADLINE_SECONDS",
    "STUDIO_FINAL_CUT_STORE_SECONDS",
    "STUDIO_FINAL_CUT_LEASE_SECONDS",
    "STUDIO_FINAL_CUT_FFMPEG_THREADS",
    "STUDIO_FINAL_CUT_INTERVAL_SECONDS",
    "STUDIO_FINAL_CUT_WORKER_IN_PROCESS",
    # The MCP server (which needs the public API origins).
    "MCP_ENABLED",
    "MCP_ACCESS_TOKEN_TTL_SECONDS",
    "MCP_REFRESH_TOKEN_TTL_DAYS",
    "MCP_AUTHORIZATION_CODE_TTL_SECONDS",
    "MCP_AUTHORIZATION_REQUEST_TTL_SECONDS",
    "MCP_UNUSED_CLIENT_TTL_HOURS",
    "MCP_MAX_UNUSED_CLIENTS",
    "MCP_REVOKED_GRANT_RETENTION_DAYS",
    "MCP_SWEEP_INTERVAL_SECONDS",
    "MCP_CONSENT_FRONTEND_PATH",
    "MCP_ALLOWED_ORIGINS",
    "API_PUBLIC_URL_VEX",
    "API_PUBLIC_URL_SYNTHARA",
    # GPU sessions and NowPayments.
    "VASTAI_API_KEY",
    "AISHA_CF_API_TOKEN",
    "AISHA_CF_ACCOUNT_ID",
    "AISHA_CF_ZONE_ID",
    "AISHA_CF_TUNNEL_DOMAIN",
    "AI_BUNDLES_GITHUB_TOKEN",
    "GITHUB_APP_ID",
    "GITHUB_APP_INSTALLATION_ID",
    "GITHUB_APP_PRIVATE_KEY_B64",
    "AI_BUNDLES_REPO_URL",
    "AI_BUNDLES_BRANCH",
    "AISHA_REPO_URL",
    "AISHA_BRANCH",
    "AISHA_COMFYUI_HOST",
    "HF_TOKEN",
    "CIVITAI_API_TOKEN",
    "APEX_CALLBACK_URL",
    "PROVISIONING_SCRIPT_REF",
    "PROVISIONING_SCRIPT_DEV_REF",
    "AISHA_POLLER_ENABLED",
    "AISHA_POLLER_TICK_INTERVAL_SECONDS",
    "AISHA_POLLER_MAX_CONCURRENT_POLLS",
    "AISHA_POLLER_JOB_AGE_WARNING_SECONDS",
    "AISHA_POLLER_JOB_AGE_TIMEOUT_SECONDS",
    "AISHA_POLLER_COMFYUI_REQUEST_TIMEOUT_SECONDS",
    "NOWPAYMENTS_API_KEY_VEX",
    "NOWPAYMENTS_IPN_SECRET_VEX",
    "NOWPAYMENTS_IPN_CALLBACK_URL",
    "NOWPAYMENTS_API_BASE",
)

# `      NAME: ${NAME:-default}` - the default may itself be `${OTHER:-value}`.
_ENTRY = re.compile(r"^ +([A-Z][A-Z0-9_]*): \$\{\1:-(.*)\}\s*$", re.MULTILINE)


def compose_defaults(path: Path) -> dict[str, str]:
    """``{NAME: default}`` for every ``NAME: ${NAME:-default}`` line of a compose file."""
    return dict(_ENTRY.findall(path.read_text()))


def drop_compose_forwarded_env() -> None:
    """Remove forwarded names before app settings are cached during test collection."""
    for name in COMPOSE_FORWARDED_ENV:
        os.environ.pop(name, None)


def scrub_compose_forwarded_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove what the dev compose forwards from the developer's .env.

    (``_env_file=None`` skips the file, not the process env.)
    """
    for name in COMPOSE_FORWARDED_ENV:
        monkeypatch.delenv(name, raising=False)
