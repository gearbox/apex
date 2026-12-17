"""The studio / LLM settings reach the API container, and compose defaults are safe.

Compose passes only the variables an ``environment:`` block names, so a setting that is
missing there can never be switched on in a deployment.

A compose default must not contain JSON: older Compose releases (seen on 2.17; fixed by
2.24) end ``${VAR:-{}}`` at the first ``}`` and append a stray ``}`` to a *set* value
(staging failed to boot with ``LLM_MODELS`` = valid JSON + ``}``). JSON settings are passed
as ``${VAR:-}`` and ``Settings`` reads a blank value as the field's default (``JsonFromEnv``).

Deployment defaults keep the artist chat on ``grok`` (memory drafts follow the chat model).
Structured run kinds go to ``qwen`` through ``STUDIO_LLM_MODEL_BY_KIND``, which the env templates set.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.core.config import Settings
from src.core.enums import StudioRunKind
from tests.env_isolation import compose_defaults
from tests.unit.helpers import hermetic_settings

_REPO_ROOT = Path(__file__).parent.parent.parent

# Files that define the api service's environment block themselves: the base file (dev,
# prod and staging extend it) and the standalone Portainer stack.
_COMPOSE_FILES = (
    _REPO_ROOT / "docker-compose.yml",
    _REPO_ROOT / "docker-compose.portainer-staging.yml",
)
_ALL_COMPOSE_FILES = tuple(sorted(_REPO_ROOT.glob("docker-compose*.yml")))
_ENV_TEMPLATES = (_REPO_ROOT / ".env.example", _REPO_ROOT / ".env.staging.example")

_STUDIO_VARS = (
    "STUDIO_ENABLED",
    "STUDIO_RUNS_ENABLED",
    "STUDIO_CHAT_ENABLED",
    "LLM_MODELS",
    "LLM_DEFAULT_MODEL",
    "STUDIO_LLM_MODEL_BY_KIND",
    "STUDIO_CHAT_MODEL",
    "STUDIO_CHAT_MODEL_BY_PRODUCT",
    "STUDIO_MEMORY_DRAFT_MODEL",
    # The keys LLM_MODELS names by api_key_env must be process env vars too.
    "XAI_API_KEY",
    "MODEL_STUDIO_API_KEY",
)
_SUNO_VARS = (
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
)
_STUDIO_VARS += _SUNO_VARS
_TAKE_VARS = (
    "STUDIO_TAKES_IN_FLIGHT_PER_USER",
    "STUDIO_TAKES_QUEUED_PER_USER",
    "STUDIO_TAKES_PER_SHOT",
    "STUDIO_TAKE_SUBMIT_INTERVAL_SECONDS",
    "STUDIO_TAKE_SUBMIT_BATCH",
    "STUDIO_TAKE_WORKER_IN_PROCESS",
    "STUDIO_TAKE_QUEUE_DEADLINE_SECONDS",
    "STUDIO_TAKE_LEASE_SECONDS",
)
_STUDIO_VARS += _TAKE_VARS
_FINAL_CUT_VARS = (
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
)
_STUDIO_VARS += _FINAL_CUT_VARS
_MCP_VARS = (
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
    "RATE_LIMIT_MCP_REGISTER",
    "RATE_LIMIT_MCP_AUTHORIZE",
    "RATE_LIMIT_MCP_TOKEN",
)
_JSON_VARS = (
    "LLM_MODELS",
    "STUDIO_LLM_MODEL_BY_KIND",
    "STUDIO_CHAT_MODEL_BY_PRODUCT",
    "EXTERNAL_TOKEN_KEYS",
    "MCP_ALLOWED_ORIGINS",
)
_KILL_SWITCHES = (
    "STUDIO_ENABLED",
    "STUDIO_RUNS_ENABLED",
    "STUDIO_CHAT_ENABLED",
    "SUNO_LINK_ENABLED",
    "SUNO_GENERATION_ENABLED",
    "MCP_ENABLED",
)

_NESTED = re.compile(r"^\$\{([A-Z][A-Z0-9_]*):-(.*)\}$")
# An innermost `${NAME}` / `${NAME:-x}` / `${NAME-x}` / `${NAME:?x}` with no braces inside.
_INNER_REFERENCE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::?[-?+][^{}]*)?\}")
_DEFAULT_START = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*:?-")


def _resolve(value: str, defaults: dict[str, str]) -> str:
    """Resolve a nested `${OTHER:-x}` default the way compose does with nothing set."""
    nested = _NESTED.match(value)
    if nested is None:
        return value
    name, fallback = nested.groups()
    return _resolve(defaults.get(name, fallback), defaults)


def _default_values(text: str) -> list[str]:
    """Every `${VAR:-default}` / `${VAR-default}` default, read with balanced braces."""
    found: list[str] = []
    for match in _DEFAULT_START.finditer(text):
        depth, start = 1, match.end()
        for index in range(start, len(text)):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
                if depth == 0:
                    found.append(text[start:index])
                    break
    return found


def _yaml_without_comments(text: str) -> str:
    """Comment lines are not interpolated (and the compose files quote the bad pattern)."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _without_references(value: str) -> str:
    previous = None
    while previous != value:
        previous, value = value, _INNER_REFERENCE.sub("", value)
    return value


def _template_values(path: Path) -> dict[str, str]:
    return dict(re.findall(r"^([A-Z][A-Z0-9_]*)=(.*)$", path.read_text(), re.MULTILINE))


@pytest.mark.parametrize("compose_path", _ALL_COMPOSE_FILES, ids=lambda p: p.name)
def test_no_compose_default_contains_a_literal_brace(compose_path: Path) -> None:
    offending = [
        default
        for default in _default_values(_yaml_without_comments(compose_path.read_text()))
        if {"{", "}"} & set(_without_references(default))
    ]

    assert not offending, (
        f"{compose_path.name}: a default holds a literal brace, which older Compose "
        f"truncates at the first '}}' (pass ${{VAR:-}} + JsonFromEnv instead): {offending}"
    )


def test_the_brace_check_catches_the_staging_failure() -> None:
    """Guards the check above against matching nothing."""
    bad = '      LLM_MODELS: ${LLM_MODELS:-{}}\n      B: ${B:-{"plan":"qwen"}}\n'
    good = "      N: ${N:-${M:-grok}}\n      R: ${R:-redis://:${P}@redis:6379/0}\n"

    assert [_without_references(d) for d in _default_values(bad)] == ["{}", '{"plan":"qwen"}']
    assert [_without_references(d) for d in _default_values(good)] == [
        "",  # ${M:-grok} removed from N's default
        "grok",  # M's own default, found inside N
        "redis://:@redis:6379/0",
    ]
    assert _default_values(_yaml_without_comments(f"      # ${{X:-{{}}}}\n{good}")) == (
        _default_values(good)
    )


@pytest.mark.parametrize("compose_path", _COMPOSE_FILES, ids=lambda p: p.name)
def test_every_studio_var_is_forwarded(compose_path: Path) -> None:
    defaults = compose_defaults(compose_path)

    missing = [name for name in (*_STUDIO_VARS, *_MCP_VARS) if name not in defaults]

    assert not missing, f"{compose_path.name} does not forward {missing}"


@pytest.mark.parametrize("compose_path", _COMPOSE_FILES, ids=lambda p: p.name)
def test_kill_switches_default_off_and_json_settings_default_blank(compose_path: Path) -> None:
    defaults = compose_defaults(compose_path)

    assert {name: defaults[name] for name in _KILL_SWITCHES} == dict.fromkeys(
        _KILL_SWITCHES, "false"
    )
    assert {name: defaults[name] for name in _JSON_VARS} == dict.fromkeys(_JSON_VARS, "")


@pytest.mark.parametrize("compose_path", _COMPOSE_FILES, ids=lambda p: p.name)
def test_compose_defaults_load_and_keep_the_chat_on_grok(
    compose_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    defaults = compose_defaults(compose_path)
    for name in _STUDIO_VARS:
        monkeypatch.setenv(name, _resolve(defaults[name], defaults))

    settings = hermetic_settings()

    assert settings.llm_models == {}
    assert not dict(settings.studio_llm_model_by_kind)
    assert settings.studio_chat_model_by_product == {}
    assert settings.studio_chat_model_key_default == "grok"
    assert settings.studio_memory_draft_model == "grok"
    assert settings.llm_default_model == "grok"
    assert not settings.studio_enabled


@pytest.mark.parametrize("compose_path", _COMPOSE_FILES, ids=lambda p: p.name)
def test_every_suno_compose_default_is_the_settings_default(
    compose_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-blank code default must be repeated in compose: a blank value would override it."""
    expected = hermetic_settings()
    defaults = compose_defaults(compose_path)
    assert "SUNO_STREAM_HOST_SUFFIXES" not in defaults
    for name in _SUNO_VARS:
        monkeypatch.setenv(name, defaults[name].strip('"'))

    loaded = hermetic_settings()

    for name in _SUNO_VARS:
        field = name.lower()
        assert getattr(loaded, field) == getattr(expected, field), name


@pytest.mark.parametrize("compose_path", _COMPOSE_FILES, ids=lambda p: p.name)
def test_every_take_compose_default_is_the_settings_default(
    compose_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shot-take settings are forwarded with the code's own defaults, so a blank never wins."""
    expected = hermetic_settings()
    defaults = compose_defaults(compose_path)
    for name in _TAKE_VARS:
        monkeypatch.setenv(name, defaults[name].strip('"'))

    loaded = hermetic_settings()

    for name in _TAKE_VARS:
        field = name.lower()
        assert getattr(loaded, field) == getattr(expected, field), name


@pytest.mark.parametrize("compose_path", _COMPOSE_FILES, ids=lambda p: p.name)
def test_every_final_cut_compose_default_is_the_settings_default(
    compose_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The final-cut settings are forwarded with the code's own defaults, so a blank never wins."""
    expected = hermetic_settings()
    defaults = compose_defaults(compose_path)
    for name in _FINAL_CUT_VARS:
        monkeypatch.setenv(name, defaults[name])

    loaded = hermetic_settings()

    for name in _FINAL_CUT_VARS:
        field = name.lower()
        assert getattr(loaded, field) == getattr(expected, field), name


@pytest.mark.parametrize("compose_path", _COMPOSE_FILES, ids=lambda p: p.name)
def test_every_mcp_compose_default_is_the_settings_default(
    compose_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The MCP settings are forwarded with the code's own defaults, so a blank never wins."""
    expected = hermetic_settings()
    defaults = compose_defaults(compose_path)
    for name in _MCP_VARS:
        monkeypatch.setenv(name, defaults[name])

    loaded = hermetic_settings()

    for name in _MCP_VARS:
        field = name.lower()
        assert getattr(loaded, field) == getattr(expected, field), name


@pytest.mark.parametrize("template", _ENV_TEMPLATES, ids=lambda p: p.name)
def test_env_templates_that_name_the_take_settings_use_the_code_defaults(template: Path) -> None:
    values = _template_values(template)
    expected = hermetic_settings()
    for name in _TAKE_VARS:
        if name in values:
            assert str(getattr(expected, name.lower())).lower() == values[name].lower(), name


def test_the_env_example_names_every_final_cut_setting_with_its_default() -> None:
    values = _template_values(_ENV_TEMPLATES[0])
    expected = hermetic_settings()
    for name in _FINAL_CUT_VARS:
        assert str(getattr(expected, name.lower())).lower() == values[name].lower(), name


def test_memory_draft_model_follows_the_chat_model() -> None:
    defaults = compose_defaults(_COMPOSE_FILES[0])
    switched = {**defaults, "STUDIO_CHAT_MODEL": "qwen"}

    assert _resolve(defaults["STUDIO_MEMORY_DRAFT_MODEL"], defaults) == "grok"
    assert _resolve(switched["STUDIO_MEMORY_DRAFT_MODEL"], switched) == "qwen"


@pytest.mark.parametrize("template", _ENV_TEMPLATES, ids=lambda p: p.name)
def test_env_templates_route_structured_runs_to_qwen_and_chat_like_compose(template: Path) -> None:
    compose = compose_defaults(_COMPOSE_FILES[0])
    values = _template_values(template)

    assert json.loads(values["STUDIO_LLM_MODEL_BY_KIND"]) == {
        "plan": "qwen",
        "lyrics": "qwen",
        "revise_lyrics": "qwen",
        "storyboard": "qwen",
    }
    assert "qwen" in json.loads(values["LLM_MODELS"])
    for name in ("STUDIO_CHAT_MODEL", "LLM_DEFAULT_MODEL"):
        assert values[name] == compose[name], name


@pytest.mark.parametrize("name", _JSON_VARS)
@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_json_setting_means_its_default(
    name: str, blank: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, blank)

    settings = hermetic_settings()

    default = Settings.model_fields[name.lower()].get_default(call_default_factory=True)
    assert default in ({}, [])
    assert getattr(settings, name.lower()) == default


def test_json_settings_still_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STUDIO_LLM_MODEL_BY_KIND", '{"plan":"qwen"}')
    monkeypatch.setenv("STUDIO_CHAT_MODEL_BY_PRODUCT", '{"synthara":"qwen"}')

    settings = hermetic_settings()

    assert dict(settings.studio_llm_model_by_kind) == {StudioRunKind.PLAN: "qwen"}
    assert settings.studio_chat_model_by_product == {"synthara": "qwen"}


@pytest.mark.parametrize("value", ['{"plan":"qwen"}}', "not json"])
def test_malformed_json_names_the_setting_not_the_value(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STUDIO_LLM_MODEL_BY_KIND", value)

    with pytest.raises(ValidationError) as caught:
        hermetic_settings()

    message = str(caught.value)
    assert "studio_llm_model_by_kind" in message
    assert "must be a JSON object" in message
    assert value not in message


def test_init_kwargs_bypass_the_env_decoding() -> None:
    settings = hermetic_settings(studio_llm_model_by_kind={StudioRunKind.PLAN: "qwen"})

    assert dict(settings.studio_llm_model_by_kind) == {StudioRunKind.PLAN: "qwen"}


def test_the_entry_pattern_matches_something() -> None:
    """Guards against the pattern silently matching nothing after a syntax change."""
    for compose_path in _COMPOSE_FILES:
        assert len(compose_defaults(compose_path)) > 20, compose_path.name
