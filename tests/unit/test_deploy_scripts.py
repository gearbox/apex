"""SOPS wrappers and production deployment ordering, using throwaway command stubs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import pytest

from src.api.services.token_revocation import _epoch_key
from src.cli.preflight import check
from src.core.config import Settings
from src.core.enums import Product

_ROOT = Path(__file__).resolve().parents[2]
_DEPLOY = _ROOT / "deploy"
_DEPLOY_SHA = "a" * 40
# What the scripts themselves read; a developer may have any of these exported.
_WRAPPER_ENV = (
    "APEX_SECRETS",
    "APEX_SECRETS_DIR",
    "APEX_STATE_DIR",
    "SOPS_AGE_KEY_FILE",
    "API_IMAGE",
)
_SECRETS_REV = "b" * 64
_SECRET_KEYS = (
    "POSTGRES_PASSWORD",
    "REDIS_PASSWORD",
    "JWT_SECRET_KEY",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "VAPID_PRIVATE_KEY",
    "CLOUDFLARE_TUNNEL_TOKEN",
)


def _write_executable(path: Path, source: str) -> None:
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)


def _secret_repo(root: Path, keys: tuple[str, ...] = _SECRET_KEYS) -> Path:
    secrets = root / "apex-secrets"
    document = secrets / "environments" / "dev" / "apex.enc.yaml"
    document.parent.mkdir(parents=True)
    document.write_text("".join(f"{key}: ENC[test-ciphertext]\n" for key in keys), encoding="utf-8")
    return secrets


def _path_env(bin_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if name not in _WRAPPER_ENV}
    env["PATH"] = os.pathsep.join(
        [str(bin_dir), str(Path(sys.executable).parent), "/usr/bin", "/bin"]
    )
    if extra:
        env.update(extra)
    return env


def _stub_sops(bin_dir: Path, *, shell: str = "/bin/sh") -> None:
    _write_executable(
        bin_dir / "sops",
        f'#!/bin/sh\nexec {shell} -c "$4"\n',
    )


def _run(script: Path, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - script path and all child arguments are test fixtures.
        ["/bin/bash", str(script), *args],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/dash"])
def test_with_secrets_preserves_argv_exactly(tmp_path: Path, shell: str) -> None:
    if not Path(shell).exists():
        pytest.skip(f"{shell} is unavailable")
    secrets = _secret_repo(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub_sops(bin_dir, shell=shell)
    capture = tmp_path / "capture.py"
    capture.write_text("import json, sys; print(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    args = (
        "a value with spaces",
        "$HOME",
        "a'single'quote",
        "",
        "line1\nline2",
        "a\tb",
        "trailing\n\n",
        "back\\slash",
        "a\\nb",
        "$(id) `id`",
        "*",
        "é č 日本",
    )

    result = _run(
        _DEPLOY / "with-secrets.sh",
        "dev",
        sys.executable,
        str(capture),
        *args,
        env=_path_env(bin_dir, {"APEX_SECRETS_DIR": str(secrets)}),
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == list(args)


def test_with_secrets_returns_child_exit_code(tmp_path: Path) -> None:
    secrets = _secret_repo(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub_sops(bin_dir)

    result = _run(
        _DEPLOY / "with-secrets.sh",
        "dev",
        sys.executable,
        "-c",
        "raise SystemExit(37)",
        env=_path_env(bin_dir, {"APEX_SECRETS_DIR": str(secrets)}),
    )

    assert result.returncode == 37


def test_secrets_off_runs_dev_without_sops_and_is_refused_for_prod(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    env = _path_env(bin_dir, {"APEX_SECRETS": "off"})

    dev_result = _run(
        _DEPLOY / "with-secrets.sh", "dev", sys.executable, "-c", "print('ran')", env=env
    )
    prod_result = _run(
        _DEPLOY / "with-secrets.sh", "prod", sys.executable, "-c", "print('ran')", env=env
    )

    assert dev_result.returncode == 0
    assert dev_result.stdout.strip() == "ran"
    assert prod_result.returncode != 0
    assert "APEX_SECRETS=off is for dev only" in prod_result.stderr
    assert "ran" not in prod_result.stdout


@pytest.mark.parametrize("failure", ["document", "sops"])
def test_missing_sops_inputs_fail_before_running_command(tmp_path: Path, failure: str) -> None:
    secrets = _secret_repo(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if failure == "document":
        (secrets / "environments" / "dev" / "apex.enc.yaml").unlink()
    else:
        (bin_dir / "sops").unlink(missing_ok=True)
    marker = tmp_path / "ran"
    env = _path_env(bin_dir, {"APEX_SECRETS_DIR": str(secrets)})

    result = _run(
        _DEPLOY / "with-secrets.sh",
        "dev",
        sys.executable,
        "-c",
        f"from pathlib import Path; Path({str(marker)!r}).touch()",
        env=env,
    )

    assert result.returncode != 0
    assert not marker.exists()
    assert (
        "no secrets document" in result.stderr
        if failure == "document"
        else "sops is not installed" in result.stderr
    )


def test_check_secrets_names_unforwarded_key_without_printing_value(tmp_path: Path) -> None:
    secrets = _secret_repo(tmp_path, ("USED_SECRET", "UNUSED_SECRET"))
    document = secrets / "environments" / "dev" / "apex.enc.yaml"
    document.write_text(
        "USED_SECRET: ENC[used-value]\nUNUSED_SECRET: ENC[never-print-this]\n", encoding="utf-8"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub_sops(bin_dir)
    _write_executable(
        bin_dir / "docker",
        "#!/bin/sh\nprintf 'NAME DESCRIPTION DEFAULT\\nUSED_SECRET\\n'\n",
    )

    result = _run(
        _DEPLOY / "check-secrets.sh",
        "dev",
        env=_path_env(bin_dir, {"APEX_SECRETS_DIR": str(secrets)}),
    )

    assert result.returncode != 0
    assert "UNUSED_SECRET" in result.stderr
    assert "never-print-this" not in result.stdout + result.stderr


def _deployment_fixture(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    root = tmp_path / "apex"
    deploy = root / "deploy"
    deploy.mkdir(parents=True)
    for name in ("with-secrets.sh", "compose.sh", "check-secrets.sh", "deploy.sh", "backup-lib.sh"):
        shutil.copy2(_DEPLOY / name, deploy / name)
    # backup.sh itself is tested end to end in tests/deploy/backup_restore.sh.
    _write_executable(
        deploy / "backup.sh",
        '#!/bin/sh\necho "backup.sh" >> "$DOCKER_LOG"\nexit "${BACKUP_STATUS:-0}"\n',
    )
    (root / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (root / "docker-compose.prod.yml").write_text("services: {}\n", encoding="utf-8")
    secrets = tmp_path / "apex-secrets"
    document = secrets / "environments" / "prod" / "apex.enc.yaml"
    document.parent.mkdir(parents=True)
    document.write_text(
        "".join(f"{key}: ENC[test-ciphertext]\n" for key in _SECRET_KEYS), encoding="utf-8"
    )
    (document.parent / "config.env").write_text(
        "SUPPORT_EMAIL=ops@example.invalid\n", encoding="utf-8"
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub_sops(bin_dir)
    _write_executable(
        bin_dir / "git",
        "#!/bin/bash\n"
        'case "$*" in\n'
        "  *'rev-parse --short HEAD'*) printf '%s\\n' \"${SECRETS_REV}\" ;;\n"
        "  *'rev-parse --verify --quiet'*) printf '%s\\n' \"${DEPLOY_SHA}\" ;;\n"
        "  *'merge-base --is-ancestor'*) exit \"${ANCESTOR_STATUS:-0}\" ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n",
    )
    _write_executable(
        bin_dir / "flock",
        '#!/bin/sh\nexit "${FLOCK_STATUS:-0}"\n',
    )
    _write_executable(
        bin_dir / "docker",
        "#!/bin/bash\n"
        'args="$*"\n'
        'printf \'%s\\n\' "$args" >> "$DOCKER_LOG"\n'
        'case "$args" in\n'
        "  *'config --variables'*) printf 'NAME DESCRIPTION DEFAULT\\n'; "
        "printf '%s\\n' \"${SECRET_VARIABLES}\"; exit 0 ;;\n"
        "  *'config --services'*) printf 'api\\nmigrations\\n'; "
        "[ \"${ANALYZER_SERVICE:-}\" = true ] && printf 'audio-analyzer\\n'; exit 0 ;;\n"
        "  *'src.cli.preflight'*) [ \"${DOCKER_FAIL:-}\" = preflight ] && exit 31 ;;\n"
        "  *'audio_analysis --check'*) [ \"${DOCKER_FAIL:-}\" = analyzer ] && exit 33 ;;\n"
        "  *'migrations'*) [ \"${DOCKER_FAIL:-}\" = migrations ] && exit 32 ;;\n"
        "  *'printenv POSTGRES_DB'*) echo apex ;;\n"
        "  *'exec psql'*) [ \"${DOCKER_FAIL:-}\" = psql ] && exit 34; cat >/dev/null; "
        "printf '%s\\n' \"${DATABASE_IN_USE:-t}\" ;;\n"
        '  *\'exec -T api curl\'*) printf \'{"build_sha":"%s"}\\n\' "${READY_BUILD_SHA}" ;;\n'
        "esac\n"
        "exit 0\n",
    )
    state = tmp_path / "state"
    state.mkdir()
    log = tmp_path / "docker.log"
    env = _path_env(
        bin_dir,
        {
            "APEX_SECRETS_DIR": str(secrets),
            "APEX_STATE_DIR": str(state),
            "DOCKER_LOG": str(log),
            "DEPLOY_SHA": _DEPLOY_SHA,
            "SECRETS_REV": _SECRETS_REV,
            "READY_BUILD_SHA": _DEPLOY_SHA,
            "SECRET_VARIABLES": "\n".join(_SECRET_KEYS),
        },
    )
    return deploy / "deploy.sh", state, env


def _run_deploy(script: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - runs the deployment script against local stubs.
        ["/bin/bash", str(script), _DEPLOY_SHA],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _docker_calls(env: dict[str, str]) -> list[str]:
    return Path(env["DOCKER_LOG"]).read_text(encoding="utf-8").splitlines()


def test_deploy_orders_preflight_migrations_start_and_readiness(tmp_path: Path) -> None:
    script, _state, env = _deployment_fixture(tmp_path)

    result = _run_deploy(script, env)

    assert result.returncode == 0, result.stderr
    calls = _docker_calls(env)
    ordered_fragments = (
        "config --quiet",
        "config --variables",
        "pull --quiet",
        "src.cli.preflight",
        "config --services",
        "up -d --wait postgres redis",
        "backup.sh",
        "run --rm migrations",
        "up -d --wait --remove-orphans",
        "exec -T api curl",
    )
    positions = [
        next(i for i, call in enumerate(calls) if fragment in call)
        for fragment in ordered_fragments
    ]
    assert positions == sorted(positions)


def test_deploy_checks_analyzer_after_api_preflight_and_before_migrations(
    tmp_path: Path,
) -> None:
    script, _state, env = _deployment_fixture(tmp_path)
    env["ANALYZER_SERVICE"] = "true"

    result = _run_deploy(script, env)

    assert result.returncode == 0, result.stderr
    calls = _docker_calls(env)
    preflight = next(i for i, call in enumerate(calls) if "src.cli.preflight" in call)
    check = next(i for i, call in enumerate(calls) if "audio_analysis --check" in call)
    migrations = next(i for i, call in enumerate(calls) if "run --rm migrations" in call)
    assert preflight < check < migrations
    assert "run --rm --no-deps -T audio-analyzer" in calls[check]


def test_deploy_does_not_run_analyzer_check_without_its_profile(tmp_path: Path) -> None:
    script, _state, env = _deployment_fixture(tmp_path)

    result = _run_deploy(script, env)

    assert result.returncode == 0, result.stderr
    assert not any("audio_analysis --check" in call for call in _docker_calls(env))


def test_analyzer_check_failure_stops_before_migrations(tmp_path: Path) -> None:
    script, _state, env = _deployment_fixture(tmp_path)
    env["ANALYZER_SERVICE"] = "true"
    env["DOCKER_FAIL"] = "analyzer"

    result = _run_deploy(script, env)

    assert result.returncode != 0
    calls = _docker_calls(env)
    assert any("audio_analysis --check" in call for call in calls)
    assert not any("run --rm migrations" in call for call in calls)


@pytest.mark.parametrize("failure", ["preflight", "migrations"])
def test_deploy_failure_does_not_replace_api(tmp_path: Path, failure: str) -> None:
    script, _state, env = _deployment_fixture(tmp_path)
    env["DOCKER_FAIL"] = failure

    result = _run_deploy(script, env)

    assert result.returncode != 0
    calls = _docker_calls(env)
    assert not any("up -d --wait --remove-orphans" in call for call in calls)
    if failure == "preflight":
        assert not any("up -d --wait postgres redis" in call for call in calls)
        assert not any("run --rm migrations" in call for call in calls)
    else:
        assert any("up -d --wait postgres redis" in call for call in calls)


def test_deploy_without_a_backup_migrates_nothing(tmp_path: Path) -> None:
    script, _state, env = _deployment_fixture(tmp_path)
    env["BACKUP_STATUS"] = "1"

    result = _run_deploy(script, env)

    assert result.returncode != 0
    assert "backup failed: nothing was migrated" in result.stderr
    assert not any("run --rm migrations" in call for call in _docker_calls(env))


def test_deploy_skips_the_backup_of_a_database_nobody_uses(tmp_path: Path) -> None:
    script, _state, env = _deployment_fixture(tmp_path)
    env["DATABASE_IN_USE"] = "f"

    result = _run_deploy(script, env)

    assert result.returncode == 0, result.stderr
    calls = _docker_calls(env)
    assert "backup.sh" not in calls
    assert any("run --rm migrations" in call for call in calls)


def test_deploy_stops_when_it_cannot_tell_whether_the_database_is_in_use(tmp_path: Path) -> None:
    script, _state, env = _deployment_fixture(tmp_path)
    env["DOCKER_FAIL"] = "psql"

    result = _run_deploy(script, env)

    assert result.returncode != 0
    assert "cannot tell whether the database is in use" in result.stderr
    assert not any("run --rm migrations" in call for call in _docker_calls(env))


def test_check_secrets_accepts_the_backup_keys_only_in_production(tmp_path: Path) -> None:
    keys = (
        "BACKUP_R2_ACCESS_KEY_ID",
        "BACKUP_R2_SECRET_ACCESS_KEY",
        "BACKUP_HEARTBEAT_URL",
        "RESTORE_TEST_HEARTBEAT_URL",
    )
    script, _state, env = _deployment_fixture(tmp_path)
    environments = Path(env["APEX_SECRETS_DIR"]) / "environments"
    text = "".join(f"{key}: ENC[test-ciphertext]\n" for key in keys)
    with (environments / "prod" / "apex.enc.yaml").open("a", encoding="utf-8") as document:
        document.write(text)
    (environments / "dev").mkdir()
    (environments / "dev" / "apex.enc.yaml").write_text(text, encoding="utf-8")
    check = script.parent / "check-secrets.sh"

    prod = _run(check, "prod", env=env)
    dev = _run(check, "dev", env=env)

    assert prod.returncode == 0, prod.stderr
    assert dev.returncode != 0
    assert all(key in dev.stderr for key in keys)


def test_restore_refuses_exactly_what_the_erasure_worker_cannot_repair() -> None:
    """A backup older than the erasure delay brings back accounts that nothing would erase."""
    source = (_DEPLOY / "restore.sh").read_text(encoding="utf-8")
    days = re.search(r"-le \$\(\((\d+) \* 86400\)\)", source)

    assert days is not None
    assert int(days[1]) == Settings.model_fields["account_erasure_delay_days"].default


def test_restore_revokes_access_tokens_the_way_the_api_reads_them() -> None:
    """The script writes the API's Redis keys itself. End to end: tests/deploy/backup_restore.sh."""
    user_id = UUID("0194F3A2-7C1B-7D7E-8F00-00000000000A")
    lua = (_DEPLOY / "revoke-sessions.lua").read_text(encoding="utf-8")
    source = (_DEPLOY / "restore.sh").read_text(encoding="utf-8")
    prefix = re.search(r"'SET', '([^']+)' \.\. id, now, 'EX'", lua)
    seconds = re.search(r"^REVOCATION_SECONDS=(\d+)$", source, re.MULTILINE)

    assert prefix is not None
    assert seconds is not None
    # PostgreSQL prints a UUID like Python does: lower case, with dashes.
    assert prefix[1] + str(user_id) == _epoch_key(user_id)
    settings = Settings.model_construct()
    assert int(seconds[1]) == settings.max_revocation_epoch_ttl_seconds


@pytest.mark.parametrize("unit", ["apex-backup", "apex-restore-test"])
def test_systemd_units_run_a_script_that_exists(unit: str) -> None:
    service = (_DEPLOY / "systemd" / f"{unit}.service").read_text(encoding="utf-8")
    command = re.search(r"^ExecStart=/opt/apex/(\S+)", service, re.MULTILINE)

    assert command is not None
    assert os.access(_ROOT / command[1], os.X_OK)
    assert "Persistent=true" in (_DEPLOY / "systemd" / f"{unit}.timer").read_text(encoding="utf-8")


def test_deploy_refuses_commit_that_is_not_on_master(tmp_path: Path) -> None:
    script, _state, env = _deployment_fixture(tmp_path)
    env["ANCESTOR_STATUS"] = "1"

    result = _run_deploy(script, env)

    assert result.returncode != 0
    assert "is not on master" in result.stderr
    assert not Path(env["DOCKER_LOG"]).exists()


def test_deploy_build_sha_mismatch_does_not_write_release_log(tmp_path: Path) -> None:
    script, state, env = _deployment_fixture(tmp_path)
    env["READY_BUILD_SHA"] = "c" * 40

    result = _run_deploy(script, env)

    assert result.returncode != 0
    assert not (state / "releases.log").exists()


def test_deploy_lock_busy_exits_before_git_or_compose(tmp_path: Path) -> None:
    script, _state, env = _deployment_fixture(tmp_path)
    env["FLOCK_STATUS"] = "1"

    result = _run_deploy(script, env)

    assert result.returncode != 0
    assert "another deploy is running" in result.stderr
    assert not Path(env["DOCKER_LOG"]).exists()


def test_preflight_reports_production_placeholders_and_llm_setting_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legal_root = tmp_path / "legal"
    shutil.copytree(_ROOT / "legal", legal_root)
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    llm = '{"grok":{"base_url":"https://api.x.ai/v1","api_key_env":"XAI_API_KEY","model":"grok-test"}}'
    production = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        jwt_secret_key="test-only-jwt-secret-for-preflight-tests",
        environment="production",
        legal_documents_dir=legal_root,
        studio_enabled=True,
        studio_runs_enabled=True,
        llm_models=llm,
    )
    staging = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        jwt_secret_key="test-only-jwt-secret-for-preflight-tests",
        environment="staging",
        legal_documents_dir=legal_root,
    )

    production_problems = check(production)
    staging_problems = check(staging)

    assert any("placeholder" in problem.lower() for problem in production_problems)
    assert not any("placeholder" in problem.lower() for problem in staging_problems)
    assert any("llm_models[grok]" in problem for problem in production_problems)
    assert all("XAI_API_KEY=" not in problem for problem in production_problems)


def _published_synthara(root: Path, versions: dict[str, str]) -> Path:
    """A private legal folder: synthara only, filled in, one version per document."""
    lines = ["[synthara]"]
    for doc_type, version in versions.items():
        path = root / "synthara" / doc_type / f"{version}.md"
        path.parent.mkdir(parents=True)
        path.write_text("Filled in.\n", encoding="utf-8")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(
            f'{doc_type} = [{{ version = {version}, requires_reacceptance = true, sha256 = "{digest}" }}]'
        )
    (root / "manifest.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return root


def _synthara_production(legal_documents_dir: Path) -> Settings:
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        jwt_secret_key="test-only-jwt-secret-for-preflight-tests",
        environment="production",
        served_products=frozenset({Product.SYNTHARA}),
        default_product="synthara",
        legal_documents_dir=legal_documents_dir,
    )


def test_preflight_passes_for_one_product_with_its_documents_published(tmp_path: Path) -> None:
    released = {
        path.parent.name: path.stem for path in (_ROOT / "legal" / "synthara").glob("*/*.md")
    }

    assert check(_synthara_production(_published_synthara(tmp_path, released))) == []


def test_preflight_names_a_released_version_that_is_not_published(tmp_path: Path) -> None:
    published = _published_synthara(tmp_path, {"terms": "2026-01-01", "privacy": "2026-01-01"})

    problems = check(_synthara_production(published))

    assert len(problems) == 2
    assert all("publish it first" in problem for problem in problems)
    assert any("synthara/privacy/" in problem for problem in problems)


def test_makefile_dev_targets_use_compose_wrapper() -> None:
    makefile = (_ROOT / "Makefile").read_text(encoding="utf-8")
    offenders = [
        line.strip()
        for line in makefile.splitlines()
        if "docker compose" in line and "docker-compose.test.yml" not in line
    ]

    assert offenders == []


def test_makefile_has_secret_free_local_opt_out() -> None:
    makefile = (_ROOT / "Makefile").read_text(encoding="utf-8")
    assert "APEX_SECRETS=off" not in makefile
    assert re.search(r"^dev-native:\s*$", makefile, re.MULTILINE)
