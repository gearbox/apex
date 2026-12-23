"""The test-wide environment scrub (tests/env_isolation.py) covers what Compose forwards.

A setting added to a Compose file but not to the scrub list could leak the developer's value into
every test.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests.env_isolation import COMPOSE_FORWARDED_ENV, compose_defaults

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).parent.parent.parent
# The files that define the api service's environment block themselves.
_COMPOSE_FILES = (
    _REPO_ROOT / "docker-compose.yml",
    _REPO_ROOT / "docker-compose.portainer-staging.yml",
)
_SCRUBBED = re.compile(
    r"^(STUDIO|LLM|SUNO|EXTERNAL_TOKEN|MCP|API_PUBLIC_URL"
    r"|VASTAI|AISHA|AI_BUNDLES|GITHUB_APP|HF|CIVITAI|APEX_CALLBACK|PROVISIONING|NOWPAYMENTS)_"
)


def test_the_scrub_list_is_what_the_compose_files_forward() -> None:
    forwarded = {
        name for path in _COMPOSE_FILES for name in compose_defaults(path) if _SCRUBBED.match(name)
    }

    assert forwarded == set(COMPOSE_FORWARDED_ENV)


@pytest.fixture(scope="module")
def _developer_env() -> Iterator[None]:
    """Every forwarded name set before the test starts, as inside the dev container.

    Module scope: pytest sets it up before any function-scoped fixture, the scrub included.
    """
    with pytest.MonkeyPatch.context() as patch:
        for name in COMPOSE_FORWARDED_ENV:
            patch.setenv(name, "from-the-developer")
        yield


@pytest.mark.usefixtures("_developer_env")
def test_every_test_starts_without_the_forwarded_names() -> None:
    """Without this, removing the root fixture would still pass wherever nothing is exported."""
    assert not set(COMPOSE_FORWARDED_ENV) & os.environ.keys()


def test_importing_conftest_scrubs_environment_before_app_settings_are_cached(
    tmp_path: Path,
) -> None:
    env = {name: value for name, value in os.environ.items() if name not in COMPOSE_FORWARDED_ENV}
    env["GITHUB_APP_ID"] = "123456"
    env["JWT_SECRET_KEY"] = "test-only-jwt-secret-for-conftest-isolation-check"
    env["PYTHONPATH"] = str(_REPO_ROOT)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import tests.conftest; import src.api.app; "
                "from src.core.config import get_settings; "
                "assert get_settings().github_app_id is None"
            ),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
