"""Render the production overlays with synthetic values and check their safety contracts."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from src.core.config import Settings
from src.core.enums import Product

_ROOT = Path(__file__).resolve().parents[2]
_BASE = _ROOT / "docker-compose.yml"
_PROD = _ROOT / "docker-compose.prod.yml"
_STAGING = _ROOT / "docker-compose.staging.yml"
_PORTAINER = _ROOT / "docker-compose.portainer-staging.yml"
_VARIABLE = re.compile(r"\$\{([A-Z][A-Z0-9_]*)")
_REQUIRED = re.compile(r"\$\{([A-Z][A-Z0-9_]*):\?")
_TUNNEL_TOKEN = "test-only-cloudflare-tunnel-token"
_ANALYZER_ALLOWED_ENVIRONMENT = {
    "AUDIO_ANALYSIS_CHECKPOINT",
    "AUDIO_ANALYSIS_TORCH_THREADS",
    "DATABASE_URL",
    "DB_MAX_OVERFLOW",
    "DB_POOL_SIZE",
    "ENVIRONMENT",
    "JWT_SECRET_KEY",
    "LOG_FORMAT",
    "LOG_LEVEL",
    "R2_ACCESS_KEY_ID",
    "R2_ACCOUNT_ID",
    "R2_BUCKET_NAME",
    "R2_SECRET_ACCESS_KEY",
    "REDIS_URL",
    "STUDIO_ENABLED",
}


def _assert_analyzer_environment_is_scoped(environment: dict[str, object]) -> None:
    assert set(environment) == _ANALYZER_ALLOWED_ENVIRONMENT


def _compose_available() -> None:
    if shutil.which("docker") is None:
        if "CI" in os.environ:
            pytest.fail("Docker Compose is required in CI")
        pytest.skip("Docker is not installed")
    result = subprocess.run(
        ["docker", "compose", "version"], capture_output=True, text=True, check=False, timeout=10
    )
    if result.returncode != 0:
        if "CI" in os.environ:
            pytest.fail("Docker Compose is required in CI")
        pytest.skip("Docker Compose is not installed")


def _required_values(*paths: Path) -> dict[str, str]:
    names = {name for path in paths for name in _REQUIRED.findall(path.read_text(encoding="utf-8"))}
    values = dict.fromkeys(names, "test-only-compose-value")
    values.update(
        {
            "API_IMAGE": "ghcr.io/gearbox/apex-api:sha-abcdef0",
            "JWT_SECRET_KEY": "test-only-jwt-secret-long-enough-for-validation",
            "VAPID_PRIVATE_KEY": "test-only-vapid-private-key",
            "VAPID_PUBLIC_KEY": "test-only-vapid-public-key",
            "VAPID_SUBJECT": "mailto:ops@example.invalid",
            "CLOUDFLARE_TUNNEL_TOKEN": _TUNNEL_TOKEN,
            "SERVED_PRODUCTS": '["synthara"]',
            "DEFAULT_PRODUCT": "synthara",
        }
    )
    return values


def _clean_environment(paths: tuple[Path, ...], extra: dict[str, str]) -> dict[str, str]:
    env = os.environ.copy()
    for path in paths:
        for name in _VARIABLE.findall(path.read_text(encoding="utf-8")):
            env.pop(name, None)
    for name in ("APEX_SECRETS", "APEX_SECRETS_DIR"):
        env.pop(name, None)
    env.update(extra)
    return env


def _write_env_file(path: Path, values: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(f"{name}={value}\n" for name, value in values.items()), encoding="utf-8"
    )


def _render_prod(tmp_path: Path, *, analyzer_profile: bool = False) -> dict[str, object]:
    secrets_dir = tmp_path / "apex-secrets"
    prod_dir = secrets_dir / "environments" / "prod"
    prod_dir.mkdir(parents=True)
    (prod_dir / "apex.enc.yaml").write_text(
        "CLOUDFLARE_TUNNEL_TOKEN: ENC[test-ciphertext]\n", encoding="utf-8"
    )
    (prod_dir / "config.env").write_text("SUPPORT_EMAIL=ops@example.invalid\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sops = bin_dir / "sops"
    sops.write_text('#!/bin/sh\nexec /bin/sh -c "$4"\n', encoding="utf-8")
    sops.chmod(0o755)
    values = _required_values(_BASE, _PROD)
    env = _clean_environment((_BASE, _PROD), values)
    if analyzer_profile:
        env["COMPOSE_PROFILES"] = "audio-analyzer"
    env.update(
        {
            "APEX_SECRETS_DIR": str(secrets_dir),
            "PATH": os.pathsep.join([str(bin_dir), env.get("PATH", ""), "/bin"]),
        }
    )
    result = subprocess.run(  # noqa: S603 - uses the repository's script and a throwaway SOPS stub.
        [str(_ROOT / "deploy/compose.sh"), "prod", "config", "--format", "json"],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _render_staging(tmp_path: Path, *, analyzer_profile: bool = False) -> dict[str, object]:
    values = _required_values(_BASE, _STAGING)
    env_file = tmp_path / "staging.env"
    _write_env_file(env_file, values)
    env = _clean_environment((_BASE, _STAGING), {})
    if analyzer_profile:
        env["COMPOSE_PROFILES"] = "audio-analyzer"
    result = subprocess.run(  # noqa: S603 - invokes the local Compose CLI with synthetic values.
        [
            "docker",
            "compose",
            "--project-directory",
            str(_ROOT),
            "--env-file",
            str(env_file),
            "-f",
            str(_BASE),
            "-f",
            str(_STAGING),
            "config",
            "--format",
            "json",
        ],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _render_portainer(tmp_path: Path) -> dict[str, object]:
    values = _required_values(_PORTAINER)
    env_file = tmp_path / "portainer.env"
    _write_env_file(env_file, values)
    env = _clean_environment((_PORTAINER,), {})
    result = subprocess.run(  # noqa: S603 - invokes local Compose with synthetic values.
        [
            "docker",
            "compose",
            "--project-directory",
            str(_ROOT),
            "--env-file",
            str(env_file),
            "-f",
            str(_PORTAINER),
            "config",
            "--format",
            "json",
        ],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_rendered_prod_publishes_no_port_and_mounts_only_the_legal_documents(
    tmp_path: Path,
) -> None:
    _compose_available()
    rendered = _render_prod(tmp_path)
    services = rendered["services"]
    assert isinstance(services, dict)

    assert all(not service.get("ports") for service in services.values())
    assert all(not service.get("build") for service in services.values())
    (mount,) = services["api"]["volumes"]
    assert mount["source"] == str(tmp_path / "apex-secrets" / "legal" / "published")
    assert mount["target"] == services["api"]["environment"]["LEGAL_DOCUMENTS_DIR"]
    assert mount["read_only"] is True
    # Compose omits false-valued fields when it renders its normalized JSON model.
    # Pin the source YAML setting as well as the rendered mount to prove a missing
    # published folder will fail instead of being created as an empty directory.
    assert re.search(r"^\s+create_host_path: false$", _PROD.read_text(), re.MULTILINE)


def test_prod_analyzer_is_hidden_without_profile_and_safe_when_enabled(tmp_path: Path) -> None:
    _compose_available()
    without_profile = _render_prod(tmp_path / "without-profile")
    with_profile = _render_prod(tmp_path / "with-profile", analyzer_profile=True)
    hidden_services = without_profile["services"]
    services = with_profile["services"]
    assert isinstance(hidden_services, dict)
    assert isinstance(services, dict)

    assert "audio-analyzer" not in hidden_services
    assert "audio-analyzer" in services
    assert all(not service.get("ports") for service in services.values())
    assert all(not service.get("build") for service in services.values())

    analyzer = services["audio-analyzer"]
    environment = analyzer["environment"]
    assert isinstance(environment, dict)
    _assert_analyzer_environment_is_scoped(environment)
    assert analyzer["image"] == "ghcr.io/gearbox/apex-api:sha-abcdef0-analyzer"
    assert "AUDIO_ANALYSIS_ENABLED" not in environment


def test_settings_accepts_rendered_analyzer_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _compose_available()
    rendered = _render_prod(tmp_path, analyzer_profile=True)
    services = rendered["services"]
    assert isinstance(services, dict)
    environment = services["audio-analyzer"]["environment"]
    assert isinstance(environment, dict)
    for name, value in environment.items():
        monkeypatch.setenv(name, "" if value is None else str(value))

    settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]

    assert settings.environment == "production"
    assert settings.audio_analysis_checkpoint == "final0"
    assert settings.audio_analysis_torch_threads == 2


def test_split_staging_analyzer_image_is_profile_gated_and_uses_the_api_tag(
    tmp_path: Path,
) -> None:
    _compose_available()
    hidden = _render_staging(tmp_path / "hidden")
    rendered = _render_staging(tmp_path / "enabled", analyzer_profile=True)
    hidden_services = hidden["services"]
    services = rendered["services"]
    assert isinstance(hidden_services, dict)
    assert isinstance(services, dict)

    assert "audio-analyzer" not in hidden_services
    assert "audio-analyzer" in services
    analyzer = services["audio-analyzer"]
    environment = analyzer["environment"]
    assert isinstance(environment, dict)
    _assert_analyzer_environment_is_scoped(environment)
    assert analyzer["image"] == "ghcr.io/gearbox/apex-api:sha-abcdef0-analyzer"
    assert not analyzer.get("build")
    assert not analyzer.get("ports")
    assert "AUDIO_ANALYSIS_ENABLED" not in environment


def test_portainer_staging_runs_the_derived_analyzer_image_without_a_profile(
    tmp_path: Path,
) -> None:
    _compose_available()
    rendered = _render_portainer(tmp_path)
    services = rendered["services"]
    assert isinstance(services, dict)

    analyzer = services["audio-analyzer"]
    environment = analyzer["environment"]
    assert isinstance(environment, dict)
    _assert_analyzer_environment_is_scoped(environment)
    assert analyzer["image"] == "ghcr.io/gearbox/apex-api:sha-abcdef0-analyzer"
    assert "profiles" not in analyzer
    assert not analyzer.get("build")
    assert not analyzer.get("ports")
    assert "AUDIO_ANALYSIS_ENABLED" not in environment


def test_rendered_split_staging_has_no_published_ports(tmp_path: Path) -> None:
    _compose_available()
    rendered = _render_staging(tmp_path)
    services = rendered["services"]
    assert isinstance(services, dict)

    assert all(not service.get("ports") for service in services.values())


def test_every_staging_api_environment_name_is_forwarded_in_prod(tmp_path: Path) -> None:
    _compose_available()
    prod = _render_prod(tmp_path / "prod")
    staging = _render_staging(tmp_path / "staging")
    prod_services = prod["services"]
    staging_services = staging["services"]
    assert isinstance(prod_services, dict)
    assert isinstance(staging_services, dict)
    prod_env = prod_services["api"]["environment"]
    staging_env = staging_services["api"]["environment"]
    missing = sorted(set(staging_env) - set(prod_env))

    assert missing == []


def test_settings_accepts_rendered_prod_api_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _compose_available()
    rendered = _render_prod(tmp_path)
    services = rendered["services"]
    assert isinstance(services, dict)
    api_env = services["api"]["environment"]
    assert isinstance(api_env, dict)
    for name, value in api_env.items():
        monkeypatch.setenv(name, "" if value is None else str(value))

    settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]

    assert settings.environment == "production"
    assert settings.served_products == {Product.SYNTHARA}


def test_prod_uses_cf_client_ip_and_keeps_tunnel_token_out_of_commands(
    tmp_path: Path,
) -> None:
    _compose_available()
    rendered = _render_prod(tmp_path)
    services = rendered["services"]
    assert isinstance(services, dict)
    environment = services["api"]["environment"]
    assert isinstance(environment, dict)
    cloudflared = services["cloudflared"]

    assert rendered["name"] == "apex-prod"
    assert environment["TRUSTED_IP_HEADER"] == "cf-connecting-ip"
    assert _TUNNEL_TOKEN not in str(cloudflared.get("command", ""))


# Settings that size the analyzer or exist only for it; everything else it shares with the API.
_ANALYZER_OWN_SETTINGS = {
    "AUDIO_ANALYSIS_CHECKPOINT",
    "AUDIO_ANALYSIS_TORCH_THREADS",
    "DB_MAX_OVERFLOW",
    "DB_POOL_SIZE",
}
_STACKS = {
    "prod": (_BASE, _PROD),
    "split-staging": (_BASE, _STAGING),
    "portainer": (_PORTAINER,),
}
_OVERRIDES = {
    "POSTGRES_DB": "other_db",
    "POSTGRES_USER": "other_user",
    "R2_BUCKET_NAME": "other-bucket",
    "REDIS_URL": "redis://other-redis:6379/1",
    "STUDIO_ENABLED": "true",
}


@pytest.mark.parametrize("overrides", [{}, _OVERRIDES], ids=["defaults", "overridden"])
@pytest.mark.parametrize("stack", _STACKS)
def test_the_analyzer_uses_the_same_backing_services_as_the_api(
    stack: str, overrides: dict[str, str]
) -> None:
    _compose_available()
    files = _STACKS[stack]
    env = _clean_environment(files, {**_required_values(*files), **overrides})
    env["COMPOSE_PROFILES"] = "audio-analyzer"
    command = ["docker", "compose", "--project-directory", str(_ROOT), "--env-file", os.devnull]
    for path in files:
        command += ["-f", str(path)]
    result = subprocess.run(  # noqa: S603 - invokes the local Compose CLI with synthetic values.
        [*command, "config", "--format", "json"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    assert services["audio-analyzer"]["container_name"].endswith("-staging") is (stack != "prod")
    api = services["api"]["environment"]
    analyzer = services["audio-analyzer"]["environment"]

    shared = _ANALYZER_ALLOWED_ENVIRONMENT - _ANALYZER_OWN_SETTINGS
    assert {name: analyzer[name] for name in shared} == {name: api.get(name) for name in shared}
