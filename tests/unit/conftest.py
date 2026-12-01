"""Pytest configuration and shared fixtures."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.api.security import JWTConfig, JWTService, PasswordService
from src.api.services.age_verification import AgeVerificationService
from src.api.services.auth import AuthService
from src.api.services.token_revocation import TokenRevocationService
from src.api.services.user import UserService
from src.core.config import Settings
from src.db.models import User
from src.db.repositories import UserRepository
from src.db.repositories.user_identity import UserIdentityRepository
from tests.legal_support import make_legal_acceptance_service
from tests.revocation_support import make_session_termination

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

_DEFAULT_COMFYUI_PORT: int = Settings.model_fields["comfyui_port"].default


def _nested_transaction() -> MagicMock:
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=None)
    transaction.__aexit__ = AsyncMock(return_value=False)
    return transaction


@pytest.fixture(autouse=True, scope="package")
def _suppress_configure_logging() -> Generator[None]:
    """Prevent create_app()/lifespan() from reconfiguring structlog in any unit test.

    ``configure_logging()`` replaces the global structlog processors list with a
    brand-new list object on every call. With ``cache_logger_on_first_use=True`` a
    module-level ``logger = structlog.get_logger(__name__)`` binds to whichever list is
    live the first time it logs, permanently. If a later test calls ``create_app()`` (or
    runs the real lifespan), the global list is swapped and every already-cached logger is
    stranded on the dead one, so ``structlog.testing.capture_logs()`` — which edits the
    *current* list in place — silently misses their events. Which tests fail then depends
    on collection order (a serial ``make test`` run, not ``-n auto``).

    Restoring the config afterwards (see tests/unit/test_logging.py::_reset_structlog)
    does not un-cache an already-bound proxy; the only reliable fix is to never let
    ``create_app()`` touch the global config. Logging configuration itself is tested by
    ``tests/unit/test_logging.py``, which calls ``src.core.logging.configure_logging``
    directly and is unaffected by patching the name imported into ``src.api.app``.

    Package-scoped on purpose: pytest sets up a module-scoped fixture before any
    function-scoped autouse one, so a function-scoped patch is not yet active while such a
    fixture builds the app.
    """
    with patch("src.api.app.configure_logging"):
        yield


@pytest.fixture
def mock_session() -> MagicMock:
    """Session double with the savepoint used by AuthService.provision_user."""
    session = MagicMock()
    session.begin_nested = MagicMock(side_effect=_nested_transaction)
    session.add = MagicMock()
    session.flush = AsyncMock()
    return session


@pytest.fixture
def settings() -> Settings:
    """Provide test settings."""
    return Settings(
        comfyui_host="127.0.0.1",
        comfyui_port=_DEFAULT_COMFYUI_PORT,
        debug=True,
    )


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    """Use asyncio as the async backend."""
    return "asyncio"


@pytest.fixture
def password_service() -> PasswordService:
    """Create password service for testing."""
    return PasswordService()


@pytest.fixture
def jwt_config() -> JWTConfig:
    """Create JWT config for testing."""
    return JWTConfig(
        secret_key="test_secret_key_for_testing_only_256bits",
        access_token_expire_minutes=15,
        refresh_token_expire_days=7,
    )


@pytest.fixture
def jwt_service(jwt_config: JWTConfig) -> JWTService:
    """Create JWT service for testing."""
    return JWTService(jwt_config)


@pytest.fixture
def mock_user_repository() -> AsyncMock:
    """Create mock user repository."""
    return AsyncMock(spec=UserRepository)


@pytest.fixture
def auth_service(
    mock_user_repository: AsyncMock,
    jwt_service: JWTService,
    password_service: PasswordService,
    mock_session: MagicMock,
) -> AuthService:
    """Create auth service with mocked repository."""
    return AuthService(
        legal_acceptance_service=make_legal_acceptance_service(),
        repository=mock_user_repository,
        jwt_service=jwt_service,
        password_service=password_service,
        token_revocation_service=TokenRevocationService(None, max_token_ttl_seconds=0),
        session=mock_session,
        session_termination=make_session_termination(
            user_repo=mock_user_repository,
            token_revocation=TokenRevocationService(None, max_token_ttl_seconds=0),
            session=mock_session,
        ),
    )


@pytest.fixture
def user_service(
    mock_user_repository: AsyncMock,
    password_service: PasswordService,
) -> UserService:
    """Create user service with mocked repository."""
    return UserService(
        legal_acceptance_service=make_legal_acceptance_service(),
        repository=mock_user_repository,
        password_service=password_service,
        age_verification_service=AgeVerificationService(),
        identity_repository=AsyncMock(spec=UserIdentityRepository),
        session_termination=make_session_termination(
            user_repo=mock_user_repository,
            token_revocation=TokenRevocationService(None, max_token_ttl_seconds=0),
        ),
    )


@pytest.fixture
def mock_user() -> MagicMock:
    """Create a mock user for testing."""
    user = MagicMock(spec=User)
    user.id = uuid4()
    user.email = "test@example.com"
    user.display_name = "Test User"
    user.subscription_tier = "free"
    user.is_active = True
    user.password_hash = PasswordService().hash("test_password")
    return user


@pytest.fixture
def wan_workflow_bundle(tmp_path: Path) -> Path:
    """A minimal WAN-shaped video bundle used by workflow contract tests.

    It deliberately follows the bundle-on-disk shape: ``bundle.yaml`` holds
    the v2 workflow map and ``workflow.api.json`` holds the matching ComfyUI
    API graph.  Keeping this fixture shared makes the video contract
    executable before an actual WAN bundle is checked into this repository.
    """
    bundle_dir = tmp_path / "wan-synthetic" / "260101-01"
    bundle_dir.mkdir(parents=True)
    workflow = {
        "contract_version": 2,
        "media": "video",
        "nodes": {
            "latent": {
                "id": "1",
                "class": "EmptyLatentImage",
                "inputs": {"width": "width", "height": "height", "length": "length"},
            },
            "positive_prompt": {
                "id": "2",
                "class": "CLIPTextEncode",
                "inputs": {"text": "text"},
            },
            "sampler": {
                "id": "3",
                "class": "KSampler",
                "inputs": {"seed": "seed", "steps": "steps"},
            },
            "save": {
                "id": "4",
                "class": "SaveWEBM",
                "inputs": {"filename_prefix": "filename_prefix"},
            },
        },
        "media_inputs": [
            {
                "id": "5",
                "class": "WanImageToVideo",
                "input": "image",
                "kind": "image",
                "slot": "first_frame",
                "target_role": "positive_prompt",
                "target_input": "first_frame",
            },
            {
                "id": "6",
                "class": "WanImageToVideo",
                "input": "image",
                "kind": "image",
                "slot": "last_frame",
                "target_role": "positive_prompt",
                "target_input": "last_frame",
            },
        ],
        "model_inputs": [
            {
                "id": "7",
                "class": "UNETLoader",
                "input": "unet_name",
                "model_type": "unet",
                "filename": "wan.safetensors",
            }
        ],
    }
    graph = {
        "1": {"class_type": "EmptyLatentImage", "inputs": {"width": 0, "height": 0, "length": 0}},
        "2": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "", "first_frame": ["5", 0], "last_frame": ["6", 0]},
        },
        "3": {"class_type": "KSampler", "inputs": {"seed": 0, "steps": 0}},
        "4": {"class_type": "SaveWEBM", "inputs": {"filename_prefix": ""}},
        "5": {"class_type": "WanImageToVideo", "inputs": {"image": ""}},
        "6": {"class_type": "WanImageToVideo", "inputs": {"image": ""}},
        "7": {"class_type": "UNETLoader", "inputs": {"unet_name": ""}},
    }
    (bundle_dir / "bundle.yaml").write_text(json.dumps({"workflow": workflow}))
    (bundle_dir / "workflow.api.json").write_text(json.dumps(graph))
    return bundle_dir


@pytest.fixture
def zit_workflow_bundle(tmp_path: Path) -> Path:
    """A minimal zit.cyberrealistic-shaped t2i-only image bundle.

    Mirrors the real bundle's declared-but-unadvertised ``model_sampling.shift``
    at node id ``73`` — it has no request source, so its baked value (3) must
    survive ``apply()`` untouched — and its lack of a ``negative_prompt`` role.
    """
    bundle_dir = tmp_path / "zit-synthetic" / "260101-01"
    bundle_dir.mkdir(parents=True)
    workflow = {
        "contract_version": 2,
        "media": "image",
        "nodes": {
            "latent": {
                "id": "1",
                "class": "EmptyLatentImage",
                "inputs": {"width": "width", "height": "height", "batch_size": "batch_size"},
            },
            "positive_prompt": {
                "id": "2",
                "class": "CLIPTextEncode",
                "inputs": {"text": "text"},
            },
            "sampler": {
                "id": "3",
                "class": "KSampler",
                "inputs": {
                    "seed": "seed",
                    "steps": "steps",
                    "cfg": "cfg",
                    "sampler": "sampler_name",
                    "scheduler": "scheduler",
                    "denoise": "denoise",
                },
            },
            "model_sampling": {
                "id": "73",
                "class": "ModelSamplingAuraFlow",
                "inputs": {"shift": "shift"},
            },
            "save": {
                "id": "4",
                "class": "SaveImage",
                "inputs": {"filename_prefix": "filename_prefix"},
            },
        },
        "model_inputs": [
            {
                "id": "6",
                "class": "CheckpointLoaderSimple",
                "input": "ckpt_name",
                "model_type": "checkpoints",
                "filename": "cyberrealistic.safetensors",
            }
        ],
    }
    graph = {
        "1": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": 0, "height": 0, "batch_size": 1},
        },
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": 0,
                "steps": 0,
                "cfg": 0.0,
                "sampler_name": "",
                "scheduler": "",
                "denoise": 0.0,
            },
        },
        "73": {"class_type": "ModelSamplingAuraFlow", "inputs": {"shift": 3}},
        "4": {"class_type": "SaveImage", "inputs": {"filename_prefix": ""}},
        "6": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ""}},
    }
    (bundle_dir / "bundle.yaml").write_text(json.dumps({"workflow": workflow}))
    (bundle_dir / "workflow.api.json").write_text(json.dumps(graph))
    return bundle_dir


@pytest.fixture
def video_profile_events() -> Generator[list[dict[str, Any]]]:
    """Collect ``media.video_profile`` events by patching the module logger.

    Not ``structlog.testing.capture_logs()``: with ``cache_logger_on_first_use`` the
    module-level logger in ``profile_log`` stays bound to whichever processors list was
    live on its first real call, so ``capture_logs()`` silently misses its events
    depending on test order (see ``_suppress_configure_logging``). Events are shaped like
    ``capture_logs()`` entries: ``{"event": name, **kwargs}``.
    """
    events: list[dict[str, Any]] = []

    def _record(event: str, **kwargs: Any) -> None:
        events.append({"event": event, **kwargs})

    with patch("src.api.services.media_ingest.profile_log.logger") as mock_logger:
        mock_logger.info.side_effect = _record
        yield events
