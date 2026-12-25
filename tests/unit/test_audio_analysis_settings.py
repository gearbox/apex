"""Settings of audio analysis (S4-BTa, BT-26a): defaults, bounds, the lease rule (C18), the switch,
and that every deployment surface forwards or documents them."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from src.core.config import Settings
from tests.unit.helpers import hermetic_settings

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).parent.parent.parent

_DEFAULTS: dict[str, Any] = {
    "audio_analysis_enabled": False,
    "audio_analysis_max_duration_seconds": 900,
    "audio_analysis_deadline_seconds": 300,
    "audio_analysis_lease_seconds": 600,
    "audio_analysis_max_attempts": 2,
    "audio_analysis_queue_timeout_seconds": 1800,
    "audio_analysis_active_jobs_per_user": 3,
    "audio_analysis_jobs_per_user_per_hour": 20,
    "audio_analysis_poll_interval_seconds": 5,
    "audio_analysis_sweep_interval_seconds": 60,
    "audio_analysis_checkpoint": "final0",
    "audio_analysis_checkpoint_dir": Path("/opt/beat_this"),
    "audio_analysis_torch_threads": 2,
}


def test_the_defaults_are_the_locked_ones() -> None:
    settings = hermetic_settings()

    for name, default in _DEFAULTS.items():
        assert getattr(settings, name) == default, name
        assert Settings.model_fields[name].default == default, name
    assert settings.audio_analysis_active is False


# -- C18 ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lease", "deadline"),
    [(300, 300), (299, 300), (10, 300), (1, 10)],
)
def test_a_lease_that_does_not_outlast_the_deadline_fails_validation(
    lease: int, deadline: int
) -> None:
    with pytest.raises(ValidationError) as caught:
        hermetic_settings(
            audio_analysis_lease_seconds=lease, audio_analysis_deadline_seconds=deadline
        )

    message = str(caught.value)
    assert "audio_analysis_lease_seconds" in message
    assert "audio_analysis_deadline_seconds" in message


def test_a_lease_one_second_past_the_deadline_is_valid() -> None:
    settings = hermetic_settings(
        audio_analysis_lease_seconds=301, audio_analysis_deadline_seconds=300
    )

    assert settings.audio_analysis_lease_seconds == 301


def test_raising_the_deadline_alone_past_the_default_lease_is_refused() -> None:
    # The default lease is 600 s: a 900 s deadline needs a longer lease with it.
    with pytest.raises(ValidationError, match="audio_analysis_lease_seconds"):
        hermetic_settings(audio_analysis_deadline_seconds=900)

    settings = hermetic_settings(
        audio_analysis_deadline_seconds=900, audio_analysis_lease_seconds=1200
    )
    assert settings.audio_analysis_lease_seconds > settings.audio_analysis_deadline_seconds


# -- bounds --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("audio_analysis_max_duration_seconds", 9),
        ("audio_analysis_max_duration_seconds", 3601),
        ("audio_analysis_deadline_seconds", 9),
        ("audio_analysis_deadline_seconds", 3601),
        ("audio_analysis_lease_seconds", 0),
        ("audio_analysis_max_attempts", 0),
        ("audio_analysis_max_attempts", 6),
        ("audio_analysis_queue_timeout_seconds", 59),
        ("audio_analysis_queue_timeout_seconds", 86_401),
        ("audio_analysis_active_jobs_per_user", 0),
        ("audio_analysis_active_jobs_per_user", 21),
        ("audio_analysis_jobs_per_user_per_hour", 0),
        ("audio_analysis_jobs_per_user_per_hour", 1001),
        ("audio_analysis_poll_interval_seconds", 0),
        ("audio_analysis_poll_interval_seconds", 301),
        ("audio_analysis_sweep_interval_seconds", 4),
        ("audio_analysis_sweep_interval_seconds", 3601),
        ("audio_analysis_torch_threads", 0),
        ("audio_analysis_torch_threads", 17),
    ],
)
def test_a_value_out_of_bounds_is_refused_naming_the_setting(name: str, value: int) -> None:
    with pytest.raises(ValidationError, match=name):
        hermetic_settings(**{name: value})


# -- the switch ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("studio", "analysis", "active"),
    [(False, False, False), (True, False, False), (False, True, False), (True, True, True)],
)
def test_analysis_is_active_only_with_the_studio_and_its_own_switch(
    studio: bool, analysis: bool, active: bool
) -> None:
    settings = hermetic_settings(studio_enabled=studio, audio_analysis_enabled=analysis)

    assert settings.audio_analysis_active is active


def test_the_switch_is_read_from_its_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUDIO_ANALYSIS_ENABLED", "true")
    monkeypatch.setenv("AUDIO_ANALYSIS_QUEUE_TIMEOUT_SECONDS", "600")

    settings = hermetic_settings()

    assert settings.audio_analysis_enabled is True
    assert settings.audio_analysis_queue_timeout_seconds == 600


@pytest.mark.parametrize("checkpoint", ["final0", "small0"])
def test_supported_checkpoint_names_are_accepted(checkpoint: str) -> None:
    settings = hermetic_settings(audio_analysis_checkpoint=checkpoint)

    assert settings.audio_analysis_checkpoint == checkpoint


def test_another_checkpoint_name_is_refused() -> None:
    with pytest.raises(ValidationError, match="audio_analysis_checkpoint"):
        hermetic_settings(audio_analysis_checkpoint="unknown")


def test_checkpoint_and_torch_settings_read_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUDIO_ANALYSIS_CHECKPOINT", "small0")
    monkeypatch.setenv("AUDIO_ANALYSIS_CHECKPOINT_DIR", "beat-checkpoints")
    monkeypatch.setenv("AUDIO_ANALYSIS_TORCH_THREADS", "4")

    settings = hermetic_settings()

    assert settings.audio_analysis_checkpoint == "small0"
    assert settings.audio_analysis_checkpoint_dir == Path("beat-checkpoints")
    assert settings.audio_analysis_torch_threads == 4


# -- deployment surfaces -------------------------------------------------------------------------

_FORWARDING_COMPOSE_FILES = (
    _ROOT / "docker-compose.prod.yml",
    _ROOT / "docker-compose.staging.yml",
    _ROOT / "docker-compose.portainer-staging.yml",
)
_FORWARD = re.compile(
    r"^ +AUDIO_ANALYSIS_ENABLED: \$\{AUDIO_ANALYSIS_ENABLED:-([^}]*)\}\s*$", re.MULTILINE
)


@pytest.mark.parametrize("compose_path", _FORWARDING_COMPOSE_FILES, ids=lambda p: p.name)
def test_compose_forwards_the_switch_off_with_a_plain_default(compose_path: Path) -> None:
    found = _FORWARD.findall(compose_path.read_text())

    # Exactly one forward, defaulting to the literal false (no braces: the compose rule of #229).
    assert found == ["false"], f"{compose_path.name}: {found}"


@pytest.mark.parametrize(
    "compose_path", sorted(_ROOT.glob("docker-compose*.yml")), ids=lambda p: p.name
)
def test_no_compose_file_turns_the_feature_on(compose_path: Path) -> None:
    text = compose_path.read_text()

    assert not re.search(r"AUDIO_ANALYSIS_ENABLED:\s*[\"']?true", text), compose_path.name


def test_analyzer_lock_uses_the_cpu_index_without_cuda_or_nvidia_packages() -> None:
    lock = tomllib.loads((_ROOT / "uv.lock").read_text())
    packages = lock["package"]
    assert isinstance(packages, list)
    names = {package["name"] for package in packages}

    assert not any("cuda" in name or "nvidia" in name for name in names)
    for name in ("torch", "torchaudio"):
        package = next(package for package in packages if package["name"] == name)
        assert package["source"] == {"registry": "https://download.pytorch.org/whl/cpu"}


@pytest.mark.parametrize("template", [".env.example", ".env.staging.example"])
def test_the_env_templates_keep_the_switch_off(template: str) -> None:
    lines = (_ROOT / template).read_text().splitlines()

    assert "AUDIO_ANALYSIS_ENABLED=false" in lines


def test_the_env_example_and_the_reference_list_every_setting_with_its_default() -> None:
    template = (_ROOT / ".env.example").read_text().splitlines()
    reference = (_ROOT / "docs/CONFIGURATION.md").read_text()

    for name, default in _DEFAULTS.items():
        variable = name.upper()
        rendered = str(default).lower()
        assert f"{variable}={rendered}" in template, variable
        row = re.search(rf"^\| `{variable}` \| `{rendered}` \|", reference, re.MULTILINE)
        assert row is not None, variable
