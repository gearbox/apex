"""Application configuration using pydantic-settings."""

import base64
import binascii
import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from annotated_types import Le
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from limits import parse as parse_rate_limit_rule
from pydantic import BaseModel, BeforeValidator, Field, SecretStr, computed_field, model_validator
from pydantic_core import PydanticUseDefault
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from src.core.constants import (
    MIN_PROVISIONING_SCRIPT_TAG,
    PROVISIONING_REF_PATTERN,
    validate_dev_ref_is_route_safe,
)
from src.core.enums import GitHubAuthMode, Product, StudioRunKind, WorkerMode
from src.core.host_suffixes import host_matches_suffixes, is_host_suffix, parse_host_suffixes
from src.core.llm_models import (
    LlmModelEntry,
    LlmRegistryError,
    parse_model_entries,
    validate_model_entries,
    validate_model_keys,
    validate_streaming_keys,
)
from src.core.llm_tracing import TracingEnabledError, force_tracing_off
from src.core.origins import normalize_allowed_origins
from src.core.product import MCP_FEATURE, ProductConfig
from src.core.product_registry import PRODUCT_REGISTRY
from src.core.suno_scopes import SUNO_LINK_REQUIRED_SCOPES, SUNO_SPEND_SCOPE
from src.core.topup_pricing import build_tiers


class GrokBillingConfig(BaseModel):
    """Grok moderation billing policy configuration."""

    moderation_billing_policy: Literal["charge", "refund"] = "charge"
    # "charge" = no refund when respect_moderation=False
    #            (default — conservative, matches xAI's stated text API policy)
    # "refund" = refund when respect_moderation=False
    #            (use if xAI formally confirms no charge for image/video moderation)


# Unsafe placeholder that ships as the default - reject it at startup
_INSECURE_JWT_DEFAULTS: frozenset[str] = frozenset(
    {
        "CHANGE_ME_IN_PRODUCTION_USE_STRONG_SECRET_KEY_256_BITS",
        "change_me",
        "secret",
        "your-secret-key",
        "your-secure-random-key-here-use-secrets-module",
    }
)
_MIN_JWT_SECRET_BYTES = 32
_EXTERNAL_TOKEN_KEY_BYTES = 32
# external_account_links.key_id is VARCHAR(32).
_EXTERNAL_KEY_ID_MAX = 32
_SUNO_GENERATED_DOWNLOAD_HOST = "suno-data-uploads.s3.amazonaws.com"
"""The host a generated song's download URL came from (recorded 2026-11-29): generation cannot
work unless ``SUNO_DOWNLOAD_HOST_SUFFIXES`` admits it, so keeping a song is checked at boot."""


def _empty_string_to_none(value: object) -> object:
    """Make an environment variable set to whitespace behave as an unset optional value."""
    return None if isinstance(value, str) and not value.strip() else value


OptionalNonBlankStr = Annotated[str | None, BeforeValidator(_empty_string_to_none)]
# Compose passes unset optionals through as empty strings (`${VAR:-}`); these must read as unset.
OptionalInt = Annotated[int | None, BeforeValidator(_empty_string_to_none)]
OptionalSecretStr = Annotated[SecretStr | None, BeforeValidator(_empty_string_to_none)]


def _json_object_or_default(value: object) -> object:
    """Decode a JSON env value; a blank one means "use the field's default".

    Compose cannot carry a JSON default safely: older Compose releases (seen on 2.17;
    fixed by 2.24) end
    ``${VAR:-{}}`` at the first ``}``, so a *set* ``VAR`` reaches the process with a
    stray ``}`` appended. The compose files therefore pass ``${VAR:-}`` and the default
    lives here. ``NoDecode`` stops pydantic-settings decoding the value first, so a
    blank value is not a JSON error. Values that are not strings (init kwargs, tests)
    pass through unchanged.
    """
    if not isinstance(value, str):
        return value
    if not value.strip():
        raise PydanticUseDefault
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        # The message never quotes the value: LLM_MODELS can name secret env vars.
        raise ValueError("must be a JSON object") from exc


# A JSON-object setting that compose may pass as an empty string (see above).
JsonFromEnv = (NoDecode, BeforeValidator(_json_object_or_default))


def _json_array_or_default(value: object) -> object:
    """The same rule as :func:`_json_object_or_default`, for a setting that is a JSON array."""
    if not isinstance(value, str):
        return value
    if not value.strip():
        raise PydanticUseDefault
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError("must be a JSON array") from exc


# A JSON-array setting that compose may pass as an empty string.
JsonListFromEnv = (NoDecode, BeforeValidator(_json_array_or_default))


def is_public_origin(url: str, *, allow_localhost_http: bool) -> bool:
    """Whether ``url`` is a bare ``https`` origin: scheme and host, no path or trailing slash.

    Args:
        url: A configured public URL.
        allow_localhost_http: Also accept ``http`` for ``localhost`` (local development).
    """
    try:
        parsed = urlparse(url)
        _ = parsed.port  # a port that is not a number raises here
    except ValueError:
        return False
    if not parsed.hostname or parsed.path or parsed.params or parsed.query or parsed.fragment:
        return False
    if "@" in parsed.netloc or "?" in url or "#" in url:
        return False
    if parsed.scheme == "https":
        return url.startswith("https://")
    return allow_localhost_http and url.startswith("http://") and parsed.hostname == "localhost"


def parse_github_repo_url(url: str) -> tuple[str, str] | None:
    """Split ``https://github.com/{owner}/{repo}[.git]`` into ``(owner, repo)``.

    Returns ``None`` for anything else (SSH forms, other hosts, extra path segments).
    """
    if not url.startswith("https://github.com/"):
        return None
    parts = url.removeprefix("https://github.com/").removesuffix(".git").strip("/").split("/")
    return None if len(parts) != 2 or not all(parts) else (parts[0], parts[1])


def _decode_github_app_private_key(raw_b64: str) -> bytes:
    """Decode and validate the base64 ``.pem`` of a GitHub App private key.

    Raises:
        ValueError: not base64, not an unencrypted PEM key, or not an RSA key (GitHub Apps
            sign RS256). Messages are fixed strings: neither the input nor the
            underlying library's error text is ever echoed, so key material cannot
            reach a startup traceback.
    """
    try:
        pem = base64.b64decode("".join(raw_b64.split()), validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("GITHUB_APP_PRIVATE_KEY_B64 is not valid base64") from None
    try:
        key = load_pem_private_key(pem, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise ValueError(
            "GITHUB_APP_PRIVATE_KEY_B64 does not decode to an unencrypted PEM private key"
        ) from None
    if not isinstance(key, rsa.RSAPrivateKey):
        # ValueError, not TypeError: pydantic only turns ValueError into a ValidationError.
        raise ValueError(  # noqa: TRY004
            "GITHUB_APP_PRIVATE_KEY_B64 must be an RSA private key (GitHub Apps use RS256)"
        )
    return pem


def normalize_apex_callback_url(value: str) -> str | None:
    """Return a normalized absolute callback origin, or ``None`` when invalid."""
    normalized_url = value.rstrip("/")
    parsed = urlparse(normalized_url)
    try:
        port_is_valid = parsed.port is None or isinstance(parsed.port, int)
    except ValueError:
        port_is_valid = False
    if (
        not normalized_url
        or parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or not port_is_valid
        or parsed.path
        or parsed.params
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return normalized_url


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        # A ValidationError otherwise echoes (a truncated repr of) the raw env input, which
        # holds secrets such as GITHUB_APP_PRIVATE_KEY_B64 and JWT_SECRET_KEY.
        hide_input_in_errors=True,
    )

    # -------------------------------------------------------------------------
    # Generation & AI service settings
    # -------------------------------------------------------------------------

    # ComfyUI connection settings
    comfyui_host: str = Field(default="127.0.0.1", description="ComfyUI server host")
    comfyui_port: int = Field(default=18188, description="ComfyUI server port")

    # xAI Grok API settings
    xai_api_key: str = Field(
        default="",
        description="xAI API key for Grok image/video generation",
    )
    xai_api_base_url: str = Field(
        default="https://api.x.ai",
        description="xAI API base URL",
    )
    xai_timeout: int = Field(
        default=300,
        ge=30,
        le=900,
        description="xAI API timeout in seconds",
    )

    # Vast.ai API settings
    vastai_api_key: str = Field(
        default="",
        description="Vast.ai API key for GPU node management. Required for Aisha on-demand sessions.",
    )
    vastai_max_429_retries: int = Field(
        default=3,
        ge=0,
        le=10,
        description=(
            "Number of times to retry a Vast.ai API call on HTTP 429 "
            "(rate limit), honoring the Retry-After header. After exhaustion, "
            "raises VastAIRateLimitError. Each retry waits Retry-After seconds, "
            "or 1.0s fallback if absent. Zero disables retry."
        ),
    )
    vastai_max_retry_after_seconds: float = Field(
        default=10.0,
        gt=0.0,
        le=60.0,
        description=(
            "Cap on the Retry-After value apex will honor. Defends against a "
            "pathological Retry-After: 300 that would block request handlers "
            "for minutes. If Vast.ai asks for longer than this, retry budget "
            "is consumed immediately at this cap."
        ),
    )
    vastai_destroy_retry_attempts: int = Field(
        default=3,
        ge=1,
        le=5,
        description=(
            "Total destroy_instance attempts in _teardown_external_resources "
            "before marking the stop as 'teardown failed' and relying on the "
            "orphan sweeper to recover later. Exponential backoff between attempts: "
            "1s, 2s, 4s, capped at 5s (so 5 attempts wait at most 1+2+4+5 = 12s "
            "in addition to actual API call durations). Each attempt itself may "
            "wait further under HTTP 429 (see vastai_max_429_retries). "
            "Above this attempt count, the orphan sweeper recovers within "
            "orphaned_tunnel_cleanup_interval_minutes."
        ),
    )

    # --- GPU Session Provisioning (ai-bundles) ---
    github_content_token: str = Field(
        default="",
        validation_alias="AI_BUNDLES_GITHUB_TOKEN",
        description=(
            "Static GitHub PAT (the `pat` auth mode, used when GITHUB_APP_* is unset). "
            "Served by StaticGitHubTokenProvider to ProvisioningScriptService (bootstrap "
            "script from the private gearbox/aisha repo), BundleIndexService (private "
            "gearbox/ai-bundles repo) and GPU nodes (via the node token endpoint). "
            "Requires read access to BOTH repos — an ai-bundles-only-scoped token clones "
            "bundles fine but 404s on every session start. The env var name "
            "AI_BUNDLES_GITHUB_TOKEN predates the aisha-repo caller and is kept via "
            "validation_alias so no deployment's env needs to change. Read through "
            "`github_auth_mode` / the GitHubTokenProvider, never directly."
        ),
    )
    github_app_id: OptionalInt = Field(
        default=None,
        ge=1,
        validation_alias="GITHUB_APP_ID",
        description="GitHub App id. Set together with the installation id and private key.",
    )
    github_app_installation_id: OptionalInt = Field(
        default=None,
        ge=1,
        validation_alias="GITHUB_APP_INSTALLATION_ID",
        description="Installation id of the GitHub App on the owner of the two private repos.",
    )
    github_app_private_key_b64: OptionalSecretStr = Field(
        default=None,
        validation_alias="GITHUB_APP_PRIVATE_KEY_B64",
        description="base64 of the GitHub App private key .pem (base64 -w0 key.pem).",
    )
    github_app_token_refresh_margin_seconds: int = Field(
        default=600,
        ge=60,
        le=1800,
        description=(
            "An installation token is re-minted once less than this much of its 1 h "
            "lifetime remains, so tokens handed to nodes stay usable for a full command."
        ),
    )
    ai_bundles_repo_url: str = Field(
        default="https://github.com/gearbox/ai-bundles.git",
        description="Git URL for the ai-bundles repository",
    )
    ai_bundles_sync_interval_minutes: int = Field(
        default=15,
        ge=1,
        le=60,
        description="How often to git-pull ai-bundles for bundle index updates",
    )
    hf_token: str = Field(
        default="",
        description="HuggingFace token for private model downloads on GPU nodes",
    )
    civitai_api_token: str = Field(
        default="",
        description="Civitai API token for model downloads on GPU nodes",
    )
    ai_bundles_branch: str = Field(
        default="master",
        description="Git branch for ai-bundles repository (forwarded to the Aisha CLI as ACS_BUNDLES_BRANCH)",
    )
    ai_bundles_max_download_bytes: int = Field(
        default=50 * 1024 * 1024,  # 50 MB
        ge=1024,
        description=(
            "Maximum compressed tarball size (bytes) accepted from the GitHub "
            "tarball API. The legitimate ai-bundles repo is <1 MB; 50 MB is "
            "1000x headroom. Aborts download mid-stream if exceeded."
        ),
    )
    ai_bundles_max_member_count: int = Field(
        default=5000,
        ge=1,
        description=(
            "Maximum number of entries (files+dirs) accepted in the tarball. "
            "Defends against million-tiny-files inode-exhaustion bombs."
        ),
    )
    ai_bundles_max_member_size_bytes: int = Field(
        default=10 * 1024 * 1024,  # 10 MB
        ge=1024,
        description=(
            "Maximum decompressed size (bytes) for any single tarball member. "
            "Enforced both against TarInfo.size (metadata) and against actual "
            "bytes read during extraction (defends against lying-size headers)."
        ),
    )
    ai_bundles_max_uncompressed_bytes: int = Field(
        default=100 * 1024 * 1024,  # 100 MB
        ge=1024,
        description=(
            "Maximum total decompressed size (bytes) across all tarball members. "
            "Defends against many-medium-files compression-ratio bombs."
        ),
    )

    # --- Aisha CLI runtime ---
    aisha_repo_url: str = Field(
        default="https://github.com/gearbox/aisha.git",
        description="Git URL for the Aisha CLI repository (forwarded to the CLI as ACS_AISHA_REPO)",
    )
    aisha_branch: str = Field(
        default="master",
        description="Git branch for the Aisha CLI repository (forwarded to the CLI as ACS_AISHA_BRANCH)",
    )
    aisha_comfyui_host: str = Field(
        default="0.0.0.0",  # noqa: S104
        description=(
            "Host aisha's client uses to reach ComfyUI on the node (forwarded as "
            "ACS_COMFYUI_HOST). Not a cloudflared requirement: the tunnel ingress is "
            "http://localhost:{port} from inside the container."
        ),
    )

    # --- Cloudflare API (per-session GPU node tunnels — NOT the apex API's own cloudflared sidecar) ---
    aisha_cf_api_token: str = Field(
        default="",
        description=(
            "Cloudflare API token with Tunnel:Edit permission for per-session GPU node tunnels "
            "(NOT the staging API's own cloudflared sidecar — that uses CLOUDFLARE_TUNNEL_TOKEN)."
        ),
    )
    aisha_cf_account_id: str = Field(
        default="",
        description=(
            "Cloudflare account ID for per-session GPU node tunnels "
            "(NOT the staging API's own cloudflared sidecar — that uses CLOUDFLARE_TUNNEL_TOKEN)."
        ),
    )
    aisha_cf_zone_id: str = Field(
        default="",
        description=(
            "Cloudflare zone ID for the GPU tunnel domain for per-session GPU node tunnels "
            "(NOT the staging API's own cloudflared sidecar — that uses CLOUDFLARE_TUNNEL_TOKEN)."
        ),
    )
    aisha_cf_tunnel_domain: str = Field(
        default="your-gpu-domain.com",
        description=(
            "CF zone for tunnel DNS records. "
            "Base domain for GPU session tunnel hostnames for per-session GPU node tunnels "
            "(NOT the staging API's own cloudflared sidecar — that uses CLOUDFLARE_TUNNEL_TOKEN)."
            "Tunnel hostnames are constructed as gpu-{session_id_short}.{this}. "
            "Must be a single-level subdomain of the apex zone "
            "so Cloudflare Universal SSL (free plan) covers it."
        ),
    )

    aisha_cf_tunnel_prefix: str | None = Field(
        default="gpu-",
        description=(
            "Required prefix for GPU tunnel hostnames (e.g. 'gpu-'). "
            "Defends against a smuggling attack where a malicious user creates a "
            "hostname like 'abc123.evil.com.your-gpu-domain.com' that passes the "
            "endswith check but actually resolves to evil.com. By enforcing a "
            "prefix, we ensure the hostname structure is {prefix}{session_id}.{allowed_suffix}."
        ),
    )

    # --- GPU Provisioning Worker ---
    gpu_provision_poll_interval_seconds: int = Field(
        default=15,
        ge=5,
        le=60,
        description="How often to poll pending/provisioning/resuming sessions",
    )
    gpu_provision_timeout_seconds: int = Field(
        default=2000,
        ge=300,
        description=(
            "Max wall-clock seconds for a GPU session to finish provisioning (reach ready). "
            "Generous to cover large model downloads (e.g. ~28 GB) on throttled nodes. "
            "Env: GPU_PROVISION_TIMEOUT_SECONDS."
        ),
    )
    gpu_resume_timeout_minutes: int = Field(
        default=5,
        ge=1,
        le=15,
        description="Max time to wait for a paused session to resume",
    )
    provisioning_offer_walk_depth: int = Field(
        default=10,
        ge=1,
        le=20,
        description=(
            "Within a single provisioning attempt, how many cheapest offers "
            "to walk past on OfferTakenError before declaring this attempt "
            "failed. Cheap — each attempt is a quick API call. Default 10 "
            "balances 'try a few backup offers' against 'don't waste tokens "
            "on a dead inventory'."
        ),
    )
    provisioning_recreation_attempts: int = Field(
        default=1,
        ge=1,
        le=3,
        description=(
            "Total provisioning attempts before the session transitions to "
            "'failed' terminally. Each attempt creates a new Vast.ai node "
            "with fresh offers. Default 1 means 'no autonomous retry' — "
            "if the first attempt fails, the user must start a new session. "
            "This prevents unattended retries from racking up GPU billing "
            "after the user has given up."
        ),
    )
    vastai_offer_search_limit: int = Field(
        default=20,
        ge=5,
        le=50,
        description=(
            "How many offers to fetch from Vast.ai search. Larger than "
            "provisioning_offer_walk_depth so cooldown filtering cannot starve "
            "the offer walk."
        ),
    )
    gpu_provision_terminal_grace_probes: int = Field(
        default=3,
        ge=1,
        le=10,
        description=(
            "Consecutive ProbeOutcome.contract_failed results (declared checkpoint or "
            "readiness marker absent from a reachable, HTTP-200 ComfyUI) tolerated during "
            "the initial provisioning path before the session is failed as "
            "'bundle_not_deployed', refunded, and destroyed. At the default poll interval "
            "this is ~50s. Any non-contract_failed probe outcome resets the counter. Never "
            "applies to resume or additive-deployment attach (D11)."
        ),
    )
    node_cooldown_base_minutes: int = Field(
        default=30,
        ge=1,
        le=1440,
        description=(
            "Initial cooldown for a Vast.ai machine after a provisioning failure. "
            "Doubles per repeated failure within the failure window, capped at "
            "node_cooldown_max_minutes. Set equal to the max to get a fixed TTL."
        ),
    )
    node_cooldown_max_minutes: int = Field(
        default=360,
        ge=1,
        le=4320,
        description="Upper bound for the escalating machine cooldown TTL.",
    )
    node_cooldown_failure_window_hours: int = Field(
        default=24,
        ge=1,
        le=168,
        description=(
            "Sliding window for the per-machine failure counter that drives TTL "
            "escalation. Each new failure refreshes the window."
        ),
    )

    # --- Orphaned Tunnel Cleanup Worker ---
    orphaned_tunnel_cleanup_interval_minutes: int = Field(
        default=60,
        ge=5,
        le=1440,
        description="How often to run the orphaned tunnel cleanup sweep",
    )
    orphaned_tunnel_cleanup_grace_period_minutes: int = Field(
        default=10,
        ge=1,
        le=120,
        description="Tunnels younger than this are skipped by the orphan cleanup worker",
    )
    orphaned_instance_cleanup_grace_period_minutes: int = Field(
        default=5,
        ge=1,
        le=60,
        description=(
            "Skip sessions stopped/failed within this window — gives the in-flow "
            "stop logic time to complete naturally before the sweeper interferes."
        ),
    )
    orphaned_instance_cleanup_horizon_minutes: int = Field(
        default=1440,
        ge=60,
        le=10080,
        description=(
            "Don't query Vast.ai for sessions that ended longer ago than this, unless "
            "the owner closed the account (its erasure waits for the answer). After "
            "24h, an instance that wasn't destroyed has almost certainly been "
            "garbage-collected by Vast.ai. Bounded to keep the orphan sweep cost "
            "constant as the gpu_sessions table grows."
        ),
    )
    gpu_provision_worker_concurrency: int = Field(
        default=10,
        ge=1,
        le=100,
        description="Max sessions processed concurrently per provisioning worker sweep",
    )
    gpu_provision_stall_timeout_seconds: int = Field(
        default=420,
        ge=60,
        le=1800,
        description=(
            "Seconds of silence before the worker treats a provisioning session as stalled. "
            "Only activates when callbacks are flowing (last_progress_at is set); falls back to "
            "gpu_provision_timeout_seconds when no callbacks have ever arrived. "
            "A stalled session is retryable (unlike a ceiling timeout). "
            "Default 420s (7 min) is generous vs. the node's ~3s throttle. "
            "Env: GPU_PROVISION_STALL_TIMEOUT_SECONDS."
        ),
    )

    # --- GPU Session Commands (P3) ---
    gpu_command_provision_timeout_seconds: int = Field(
        default=3600,
        ge=60,
        le=86400,
        description=(
            "Deadline for a claimed bundle_provision command before the expiry "
            "sweep marks it expired. Generous — a cold-cache download legitimately "
            "runs 30+ minutes."
        ),
    )
    gpu_command_removal_timeout_seconds: int = Field(
        default=600,
        ge=30,
        le=86400,
        description="Deadline for a claimed bundle_removal command before it expires.",
    )
    gpu_command_restart_timeout_seconds: int = Field(
        default=300,
        ge=30,
        le=86400,
        description=(
            "Deadline for a claimed comfyui_restart command before it expires. A "
            "restart that takes this long is broken, not slow."
        ),
    )
    gpu_command_sweep_interval_seconds: int = Field(
        default=60,
        ge=10,
        le=600,
        description="How often GpuSessionCommandSweepWorker scans for overdue claimed commands.",
    )

    # --- GPU Deployment Orchestration (P4) ---
    gpu_deployment_orchestration_interval_seconds: int = Field(
        default=15,
        ge=5,
        le=300,
        description="How often DeploymentOrchestrationWorker scans for finished commands to advance.",
    )
    gpu_deployment_restart_drain_timeout_seconds: int = Field(
        default=900,
        ge=60,
        le=86400,
        description=(
            "Max seconds a finished provision batch waits for in-flight jobs on the "
            "session to drain before enqueuing the ComfyUI restart anyway (D35). The "
            "common case drains in seconds; this bounds the worst case so a deployment "
            "doesn't sit in pending_restart forever."
        ),
    )

    # --- Billing Finalization Reconciler ---
    billing_reconciler_interval_minutes: int = Field(
        default=10,
        ge=1,
        le=120,
        description=(
            "How often the billing reconciler scans for sessions where "
            "billing_finalized_at IS NULL AND status='stopped'. Shorter than "
            "the orphan cleanup interval (default 60min) because a stuck "
            "billing finalization means a user is potentially over- or "
            "under-charged until reconciled."
        ),
    )
    billing_reconciler_grace_period_minutes: int = Field(
        default=2,
        ge=1,
        le=30,
        description=(
            "Sessions whose stopped_at is younger than this are skipped. "
            "Avoids racing with the in-line _finalize_billing retry path "
            "which can take up to ~2s but may be longer under load."
        ),
    )
    billing_reconciler_quarantine_threshold: int = Field(
        default=10,
        ge=1,
        le=100,
        description=(
            "After this many failed reconciliation attempts, the worker logs "
            "at ERROR once (on crossing the threshold) with a quarantine flag "
            "for ops alerting; subsequent failures log at WARNING instead so "
            "the alert channel isn't re-triggered every sweep forever. The "
            "session row is NOT excluded from future sweeps and "
            "billing_finalized_at is NOT mutated — the row stays retryable, "
            "paced by billing_reconciler_backoff_base_minutes/"
            "billing_reconciler_backoff_cap_hours rather than re-attempted "
            "every sweep, so a persistently failing row can't starve the "
            "sweep budget while it waits to be retried again."
        ),
    )
    billing_reconciler_backoff_base_minutes: int = Field(
        default=5,
        ge=1,
        le=120,
        description=(
            "Base delay for the billing reconciler's per-session exponential "
            "backoff: after the Nth failed attempt, the next retry is not "
            "attempted before min(base * 2**(N-1), cap) has elapsed. Keeps a "
            "transient failure retrying quickly while a chronic one backs off."
        ),
    )
    billing_reconciler_backoff_cap_hours: int = Field(
        default=24,
        ge=1,
        le=168,
        description=(
            "Upper bound on the billing reconciler's per-session exponential "
            "backoff delay — a session that has failed many times in a row is "
            "retried at most this often, rather than the delay growing "
            "unbounded."
        ),
    )
    billing_reconciler_max_per_sweep: int = Field(
        default=50,
        ge=2,
        le=500,
        description=(
            "Maximum sessions processed per sweep, shared across the finalization "
            "and refund-reconciliation passes (finalization takes ceil(N/2), refunds "
            "the rest). Caps wall-clock time of any single sweep so a backlog can't "
            "starve the worker loop. Minimum 2: at 1 the refund pass would get "
            "1 - 1 = 0 whenever finalization has a candidate, starving refunds."
        ),
    )

    # --- GPU Session Billing ---
    gpu_session_tokens_per_minute: int = Field(
        default=100,
        ge=1,
        description=(
            "Token cost per active minute of GPU session runtime. "
            "The start-time reservation is computed as MIN_BILLABLE_MINUTES * rate "
            "(see src.api.services.gpu_session.service._MIN_BILLABLE_MINUTES). "
            "Keeping reservation and rate coupled prevents settings drift from "
            "causing over-refunds between session start and finalize."
        ),
    )

    gpu_session_stale_grace_seconds: int = Field(
        default=120,
        ge=30,
        le=600,
        description=(
            "Seconds a session may be unreachable before the health reconciler marks it stale. "
            "Must be ≥ 2× the reconciler cycle (60s default) to absorb a single transient blip. "  # noqa: RUF001
            "last_reachable_at is stamped at activation and on every healthy probe."
        ),
    )

    # --- GPU Session Credit Guard ---
    gpu_session_credit_safety_factor: float = Field(
        default=1.5,
        ge=1.0,
        description=(
            "Multiplier applied to the per-cycle token cost to derive the floor_tokens threshold. "
            "A session is terminated when balance ≤ floor_tokens. "
            "Higher values (e.g. 2.0) trigger earlier termination to avoid billing in arrears."
        ),
    )
    gpu_session_credit_warning_minutes: int = Field(
        default=20,
        ge=1,
        description=(
            "Balance threshold (in equivalent minutes of GPU time) below which a WARNING "
            "credit event is emitted. Must be > gpu_session_credit_critical_minutes."
        ),
    )
    gpu_session_credit_critical_minutes: int = Field(
        default=10,
        ge=1,
        description=(
            "Balance threshold (in equivalent minutes of GPU time) below which a CRITICAL "
            "credit event is emitted. Must be < gpu_session_credit_warning_minutes."
        ),
    )

    # --- Node -> Apex callbacks ---
    apex_callback_url: str = Field(
        default="",
        description=(
            "Externally reachable base URL for GPU node -> Apex callbacks "
            "(e.g. https://staging.your-domain.com). Forwarded to nodes as "
            "ACS_APEX_CALLBACK_URL and used as the base for the per-session "
            "PROVISIONING_SCRIPT and PROVISIONER_WEBHOOK_URL env vars (D3) — the "
            "provisioner has no other way to reach apex, so this must be the real "
            "public origin, not an internal/service-mesh address."
        ),
    )

    # --- Bootstrap script delivery (D3) ---
    provisioning_script_ref: str = Field(
        default="",
        description=(
            "Apex-owned pin for the Vast.ai bootstrap script fetched from the private "
            "gearbox/aisha repo (D2 — the Vast template no longer sets PROVISIONING_SCRIPT "
            "itself). Must match PROVISIONING_REF_PATTERN in src/core/constants.py (a "
            "vX.Y.Z tag or a full 40-hex commit SHA) unless it equals "
            "provisioning_script_dev_ref. Required for GPU sessions to start — empty is "
            "treated as a config-validation failure (503 provisioning_unavailable), the "
            "same fail-closed posture as an empty github_content_token. Tags older than "
            "v0.10.0 are rejected (they need the removed `ACS_GITHUB_TOKEN`); commit SHAs "
            "must point at v0.10.0 or later, unchecked."
        ),
    )
    provisioning_script_dev_ref: OptionalNonBlankStr = Field(
        default=None,
        description=(
            "Single additional ref (typically a branch name) accepted by "
            "GET /v1/provisioning/scripts/{variant}/{ref} outside production, for testing "
            "an unreleased bootstrap script. Ignored (never accepted) when "
            "settings.environment == 'production', regardless of this value."
        ),
    )
    provisioning_script_cache_ttl_seconds: int = Field(
        default=86400,
        ge=60,
        le=604800,
        description=(
            "Redis cache TTL for a resolved bootstrap script fetched by an immutable ref "
            "(tag or commit SHA). Long, because such a ref can never resolve to different "
            "content. Failed fetches are never cached (D5) regardless of this setting."
        ),
    )
    provisioning_script_dev_cache_ttl_seconds: int = Field(
        default=60,
        ge=5,
        le=3600,
        description=(
            "Redis cache TTL when the resolved ref is provisioning_script_dev_ref (a "
            "mutable branch, not a tag/SHA) — short, so pushing a fix during testing is "
            "visible to the next node within seconds rather than a day."
        ),
    )
    rate_limit_provisioning_script: str = Field(
        default="120/minute",
        description=(
            "Per-IP rate limit for GET /v1/provisioning/scripts/{variant}/{ref}. Generous "
            "because a legitimate node fetches once per boot/retry, but the endpoint is "
            "unauthenticated-until-token-check and reachable from the open internet."
        ),
    )

    # Grok video polling settings
    grok_video_poll_interval: int = Field(
        default=5,
        ge=1,
        le=60,
        description="Seconds between video status polls",
    )
    grok_video_max_poll_time: int = Field(
        default=600,
        ge=60,
        le=1800,
        description="Maximum seconds to poll for video completion",
    )
    grok_video_finalization_lease_seconds: int = Field(
        default=120,
        ge=30,
        le=900,
        description=(
            "Bounded PostgreSQL finalization lease for Grok video outputs. "
            "Allows recovery if a poller crashes while materializing a completed video."
        ),
    )
    grok_video_worker_in_process: bool = Field(
        default=True,
        description=(
            "Start the Grok video poller in-process. Set false only when a standalone "
            "worker (python -m src.workers.grok_video) runs this provider's poller. "
            "Both modes share one leader lease, so running both is safe. Without any "
            "poller, jobs settle only when their owner reads them."
        ),
    )
    grok_video_max_concurrent_polls: int = Field(
        default=8,
        ge=1,
        le=64,
        description="Maximum concurrent xAI status polls per Grok video worker tick.",
    )

    # Alibaba Model Studio (Wan) settings. Empty/None means not configured.
    model_studio_base_url: str = Field(
        default="",
        description=(
            "Model Studio workspace host, e.g. "
            "https://<workspace>.ap-southeast-1.maas.aliyuncs.com (https, no path)."
        ),
    )
    model_studio_api_key: SecretStr | None = Field(
        default=None,
        description="Model Studio API key (sk-...). Never logged.",
    )
    model_studio_timeout_seconds: int = Field(
        default=60,
        ge=10,
        le=300,
        description="Timeout in seconds for each Model Studio HTTP call.",
    )
    wan_video_poll_interval: int = Field(
        default=15,
        ge=5,
        le=60,
        description="Seconds between Wan video status polls (upstream recommends ~15).",
    )
    wan_video_max_poll_time: int = Field(
        default=1800,
        ge=300,
        le=7200,
        description=(
            "Maximum seconds to poll a Wan video; upstream task_id and video_url both "
            "expire after 24 h."
        ),
    )
    wan_video_finalization_lease_seconds: int = Field(
        default=180,
        ge=30,
        le=900,
        description=(
            "Bounded PostgreSQL finalization lease for Wan video outputs "
            "(1080P / 30 s files are larger than Grok's)."
        ),
    )
    wan_video_worker_in_process: bool = Field(
        default=True,
        description=(
            "Start the Wan video poller in-process. Set false only when a standalone "
            "worker (python -m src.workers.wan_video) runs this provider's poller. "
            "Both modes share one leader lease, so running both is safe. Without any "
            "poller, jobs settle only when their owner reads them."
        ),
    )
    wan_video_max_concurrent_polls: int = Field(
        default=8,
        ge=1,
        le=64,
        description="Maximum concurrent Model Studio status polls per Wan worker tick.",
    )
    wan_input_url_ttl_seconds: int = Field(
        default=3600,
        ge=300,
        le=86400,
        description="Lifetime of the presigned R2 URLs handed to Model Studio as inputs.",
    )

    # Accepted-task receipts (async video: Wan + Grok). See
    # src/api/services/video_jobs/receipts.py.
    video_task_receipt_grace_seconds: int = Field(
        default=60,
        ge=10,
        le=3600,
        description=(
            "Minimum age of an accepted-task receipt before the reconciler touches it. It "
            "only covers the gap between the receipt commit and the request's DELETE; the "
            "row lock, not this value, protects a slow request."
        ),
    )
    video_task_receipt_reconcile_interval_seconds: int = Field(
        default=30,
        ge=5,
        le=3600,
        description="Seconds between accepted-task receipt reconciler ticks (per provider).",
    )
    video_task_receipt_record_attempts: int = Field(
        default=3,
        ge=1,
        le=5,
        description="Tries to write an accepted-task receipt before giving up (ops alert).",
    )
    video_task_receipt_db_pool_size: int = Field(
        default=2,
        ge=1,
        le=10,
        description=(
            "Connections in the dedicated receipt pool. Separate from the request pool: "
            "the receipt write is autonomous while the request holds a connection."
        ),
    )
    video_task_receipt_db_max_overflow: int = Field(
        default=2, ge=0, le=10, description="Overflow connections for the receipt pool."
    )
    video_task_receipt_db_pool_timeout_seconds: int = Field(
        default=2,
        ge=1,
        le=30,
        description="Seconds to wait for a receipt-pool connection before retrying.",
    )

    # Generation defaults — bundle.yaml overrides these per-model when present
    default_steps: int = Field(default=12, description="Default generation steps")
    max_steps: int = Field(default=20, description="Maximum generation steps")
    default_cfg: float = Field(default=1.1, description="Default CFG scale")
    default_sampler: str = Field(default="euler", description="Default sampler")
    default_scheduler: str = Field(default="beta", description="Default scheduler")
    default_denoise: float = Field(default=1.0, description="Default denoise strength")
    default_resolution: str = Field(
        default="standard",
        description="Default image resolution tier (bundle.yaml overrides per-model)",
    )

    # -------------------------------------------------------------------------
    # System settings
    # -------------------------------------------------------------------------

    # API settings
    api_host: str = Field(default="0.0.0.0", description="API server host")  # noqa: S104
    api_port: int = Field(default=8000, description="API server port")
    debug: bool = Field(default=False, description="Enable debug mode")
    enable_docs: bool = Field(
        default=False,
        description=(
            "Expose the OpenAPI schema and Swagger UI at /docs. Off by default; "
            "typically enabled only in dev/staging. Never enable in production."
        ),
    )
    build_sha: str = Field(
        default="unknown",
        description="Git SHA of the running build, injected at image build time.",
    )
    environment: Literal["development", "staging", "production"] = Field(
        default="development",
        description=(
            "Deployment environment identifier. Logged at startup (app.build_info) and used "
            "to namespace worker leader-lease keys, so staging and production can never elect "
            "a shared leader if they ever end up pointed at the same Redis instance. Unrelated "
            "to the per-request product_id (vex/synthara) — this is a single value per deployed "
            "process, not per-tenant."
        ),
    )

    legal_documents_dir: Path = Field(
        default=Path("legal"),
        description=(
            "Directory holding legal/manifest.toml and legal/{product}/{doc_type}/{YYYY-MM-DD}.md. "
            "Loaded once at startup into the LegalDocumentRegistry; a manifest/file mismatch, "
            "a required document with no effective version, or (in production) an unfilled "
            "placeholder fails startup. Relative paths resolve against the working directory."
        ),
    )

    # ASGI Granian settings
    asgi_workers: int = Field(
        default=1,
        ge=1,
        le=32,
        description=(
            "Number of worker processes for ASGI server. Increase in production based on "
            "CPU cores and expected load. Values > 1 require REDIS_URL (for worker leader "
            "election) unless WORKER_MODE=api_only."
        ),
    )

    # -------------------------------------------------------------------------
    # Shared LLM registry (src/llm) - used by every feature that calls a chat model
    # -------------------------------------------------------------------------
    llm_models: Annotated[dict[str, dict[str, Any]], *JsonFromEnv] = Field(
        default_factory=dict,
        description=(
            "Model registry (env LLM_MODELS, a JSON object): key -> {base_url, api_key_env, "
            "model, structured_output, max_output_tokens, timeout_s, temperature, extra_body}. "
            "api_key_env is the NAME of a process environment variable; the key itself is never "
            "configured here. Its shape is checked whenever it is non-empty; API keys are read "
            "only when a feature that calls a model is switched on (see llm_required)."
        ),
    )
    llm_default_model: str = Field(
        default="grok",
        description=(
            "Registry key (env LLM_DEFAULT_MODEL) used by every consumer without a routing "
            "setting of its own."
        ),
    )

    # -------------------------------------------------------------------------
    # Media Project Studio
    # -------------------------------------------------------------------------
    studio_enabled: bool = Field(
        default=False,
        description=(
            "Global kill switch for /v1/studio (env STUDIO_ENABLED). When false every studio "
            "route answers 404, whatever the product's 'studio' feature flag says."
        ),
    )
    studio_runs_enabled: bool = Field(
        default=False,
        description=(
            "Separate kill switch for LLM spend (env STUDIO_RUNS_ENABLED). When false the studio "
            "run routes answer 404 and the run worker is not started. Requires LLM_MODELS / "
            "LLM_DEFAULT_MODEL (and STUDIO_LLM_MODEL_BY_KIND, if set) to be valid when true."
        ),
    )
    studio_llm_model_by_kind: Annotated[dict[StudioRunKind, str], *JsonFromEnv] = Field(
        default_factory=dict,
        description=(
            "Optional run kind -> LLM_MODELS key (env STUDIO_LLM_MODEL_BY_KIND), e.g. "
            '{"plan": "qwen"}. A kind without an entry uses LLM_DEFAULT_MODEL.'
        ),
    )
    studio_run_prices: dict[StudioRunKind, Annotated[int, Field(ge=0)]] = Field(
        default={
            StudioRunKind.PLAN: 1,
            StudioRunKind.LYRICS: 1,
            StudioRunKind.REVISE_LYRICS: 1,
            StudioRunKind.STORYBOARD: 1,
            StudioRunKind.SHOT_PROMPT: 1,
            StudioRunKind.PROMO: 1,
        },
        description=(
            "Tokens charged per run kind (env STUDIO_RUN_PRICES, a JSON object). Reserved when the "
            "run is accepted; a map without storyboard, shot_prompt or promo gets 1 for each. "
            "Refunded in full when it fails or is cancelled. 0 writes no ledger rows."
        ),
    )
    studio_run_deadline_seconds: int = Field(
        default=180, ge=30, le=600, description="Wall-clock budget of one run once it starts."
    )
    studio_run_max_concurrent: int = Field(
        default=4, ge=1, le=16, description="Runs one worker process executes at the same time."
    )
    studio_run_max_active_per_user: int = Field(
        default=3, ge=1, le=50, description="Queued + running runs one user may have."
    )
    studio_runs_per_user_per_hour: int = Field(
        default=30,
        ge=1,
        le=10_000,
        description=(
            "Runs one user may have accepted per rolling hour, counted in the database from the "
            "studio usage ledger (deleting a track does not reset it)."
        ),
    )
    studio_run_worker_interval_seconds: int = Field(
        default=2, ge=1, le=60, description="Seconds between run-worker ticks (sweep + claim)."
    )
    studio_run_worker_in_process: bool = Field(
        default=True,
        description=(
            "Start the studio run worker in-process. Set false only when another process runs it; "
            "without any worker, runs stay queued (and can be cancelled)."
        ),
    )

    # Studio shot takes (S4b): video takes of storyboard shots, sent to Wan by a worker that is
    # not the request. They spend Wan tokens through the ordinary generation path.
    studio_takes_in_flight_per_user: int = Field(
        default=3,
        ge=1,
        le=20,
        description=(
            "Takes one user may have being rendered at the same time (env "
            "STUDIO_TAKES_IN_FLIGHT_PER_USER): the submitter sends no more while this many of "
            "their jobs are queued or running. FIFO per user."
        ),
    )
    studio_takes_queued_per_user: int = Field(
        default=60,
        ge=1,
        le=1000,
        description=(
            "Takes one user may have queued or in flight (env STUDIO_TAKES_QUEUED_PER_USER); a "
            "render request that would pass it is 409 takes_queue_full."
        ),
    )
    studio_takes_per_shot: int = Field(
        default=20,
        ge=1,
        le=200,
        description=(
            "Takes one audio version keeps per shot (env STUDIO_TAKES_PER_SHOT); delete some to "
            "render more (409 shot_take_limit)."
        ),
    )
    studio_take_submit_interval_seconds: int = Field(
        default=3, ge=1, le=60, description="Seconds between submitter ticks."
    )
    studio_take_submit_batch: int = Field(
        default=10, ge=1, le=100, description="Takes the submitter claims per tick."
    )
    studio_take_worker_in_process: bool = Field(
        default=True,
        description=(
            "Start the take submitter in the API process (env STUDIO_TAKE_WORKER_IN_PROCESS). "
            "Set false only when a standalone worker (python -m src.workers.studio_take) runs: "
            "nothing else sends takes, and without it they stay queued."
        ),
    )
    studio_take_queue_deadline_seconds: int = Field(
        default=3600,
        ge=60,
        le=86_400,
        description=(
            "A take still queued this long after the request fails submit_timeout (it was never "
            "sent, so nothing is charged)."
        ),
    )
    studio_take_lease_seconds: int = Field(
        default=120,
        ge=30,
        le=900,
        description=(
            "How long a claimed take is the claimer's alone. It outlives one submit (the upstream "
            "call included); a claimer that dies leaves the take to be claimed again after it."
        ),
    )

    # Studio final cut: the picked takes and the song assembled into one music video by ffmpeg.
    studio_final_cut_price_tokens: int = Field(
        default=1,
        ge=0,
        description=(
            "Flat price of one final cut in tokens (env STUDIO_FINAL_CUT_PRICE_TOKENS), reserved "
            "when it is requested and refunded if it fails."
        ),
    )
    studio_final_cuts_in_flight_per_user: int = Field(
        default=2,
        ge=1,
        le=10,
        description=(
            "Final cuts one user may have queued or running (env "
            "STUDIO_FINAL_CUTS_IN_FLIGHT_PER_USER); one more is 429 final_cut_queue_full."
        ),
    )
    studio_final_cuts_per_audio: int = Field(
        default=20,
        ge=1,
        le=200,
        description=(
            "Final cuts one audio version keeps (env STUDIO_FINAL_CUTS_PER_AUDIO); delete some to "
            "make more (409 final_cut_limit)."
        ),
    )
    studio_final_cut_max_mb: int = Field(
        default=600,
        ge=50,
        le=2000,
        description=(
            "Largest final cut in MiB (env STUDIO_FINAL_CUT_MAX_MB): a longer or sharper one is "
            "refused before it is billed. The worker holds the file in memory, about twice over."
        ),
    )
    studio_final_cut_deadline_seconds: int = Field(
        default=1200,
        ge=60,
        le=7200,
        description=(
            "Seconds one final cut may spend reading inputs, downloading and encoding before it "
            "is stored."
        ),
    )
    studio_final_cut_store_seconds: int = Field(
        default=300,
        ge=30,
        le=1800,
        description=(
            "Time storing a finished cut may take after the deadline (ingest + upload); not a "
            "timeout: the lease must cover it."
        ),
    )
    studio_final_cut_lease_seconds: int = Field(
        default=1500,
        ge=1,
        description=(
            "How long a claimed final cut is its worker's alone. At least the assembly deadline "
            "plus the store budget; a dead worker's cut is requeued after it."
        ),
    )
    studio_final_cut_ffmpeg_threads: int = Field(
        default=2, ge=1, le=16, description="ffmpeg threads per final-cut encode."
    )
    studio_final_cut_interval_seconds: int = Field(
        default=5, ge=1, le=60, description="Seconds between final-cut worker ticks."
    )
    studio_final_cut_worker_in_process: bool = Field(
        default=True,
        description=(
            "Start the final-cut worker in the API process (env "
            "STUDIO_FINAL_CUT_WORKER_IN_PROCESS). Set false only when a standalone worker "
            "(python -m src.workers.studio_final_cut) runs: nothing else assembles cuts."
        ),
    )

    # Audio analysis ("Analyze beats"): a request queues a job, a separate analyzer process runs it.
    audio_analysis_enabled: bool = Field(
        default=False,
        description=(
            "Serve the audio-analysis job routes and run their sweeps (env AUDIO_ANALYSIS_ENABLED). "
            "When false the job routes answer 404 and no sweep runs. Choosing between existing "
            "analyses (PATCH analysis_source) needs only the studio. Nothing serves the queue "
            "unless an analyzer process runs."
        ),
    )
    audio_analysis_max_duration_seconds: int = Field(
        default=900,
        ge=10,
        le=3600,
        description=(
            "Longest audio version that may be analyzed, in seconds (env "
            "AUDIO_ANALYSIS_MAX_DURATION_SECONDS): a longer one is 422 audio_too_long_for_analysis."
        ),
    )
    audio_analysis_deadline_seconds: int = Field(
        default=300,
        ge=10,
        le=3600,
        description=(
            "Seconds one analysis may spend decoding and analyzing (env "
            "AUDIO_ANALYSIS_DEADLINE_SECONDS); past it the job fails with timeout."
        ),
    )
    audio_analysis_lease_seconds: int = Field(
        default=600,
        ge=1,
        description=(
            "How long a claimed analysis job is its analyzer's alone (env "
            "AUDIO_ANALYSIS_LEASE_SECONDS). Must exceed the deadline, or the sweep would queue a "
            "job that is still running."
        ),
    )
    audio_analysis_max_attempts: int = Field(
        default=2,
        ge=1,
        le=5,
        description=(
            "Claims after which an expired lease fails the job (attempts_exhausted) instead of "
            "queueing it again (env AUDIO_ANALYSIS_MAX_ATTEMPTS)."
        ),
    )
    audio_analysis_queue_timeout_seconds: int = Field(
        default=1800,
        ge=60,
        le=86_400,
        description=(
            "A job queued this long is failed with analyzer_unavailable (env "
            "AUDIO_ANALYSIS_QUEUE_TIMEOUT_SECONDS): no analyzer took it."
        ),
    )
    audio_analysis_active_jobs_per_user: int = Field(
        default=3,
        ge=1,
        le=20,
        description=(
            "Analysis jobs one user may have queued or running (env "
            "AUDIO_ANALYSIS_ACTIVE_JOBS_PER_USER); one more is 429 audio_analysis_rate_limited."
        ),
    )
    audio_analysis_jobs_per_user_per_hour: int = Field(
        default=20,
        ge=1,
        le=1000,
        description=(
            "Analysis jobs one user may create per hour (env "
            "AUDIO_ANALYSIS_JOBS_PER_USER_PER_HOUR); one more is 429 audio_analysis_rate_limited."
        ),
    )
    audio_analysis_poll_interval_seconds: int = Field(
        default=5,
        ge=1,
        le=300,
        description=(
            "Seconds between the analyzer's polls of the queue (env "
            "AUDIO_ANALYSIS_POLL_INTERVAL_SECONDS)."
        ),
    )
    audio_analysis_sweep_interval_seconds: int = Field(
        default=60,
        ge=5,
        le=3600,
        description=(
            "Seconds between sweeps of expired leases and stale queued jobs, run in the API "
            "process (env AUDIO_ANALYSIS_SWEEP_INTERVAL_SECONDS)."
        ),
    )
    audio_analysis_checkpoint: Literal["final0", "small0"] = Field(
        default="final0",
        description=(
            "Beat This! checkpoint to load in the standalone analyzer (env "
            "AUDIO_ANALYSIS_CHECKPOINT)."
        ),
    )
    audio_analysis_checkpoint_dir: Path = Field(
        default=Path("/opt/beat_this"),
        description=(
            "Directory containing the Beat This! checkpoint files (env "
            "AUDIO_ANALYSIS_CHECKPOINT_DIR)."
        ),
    )
    audio_analysis_torch_threads: int = Field(
        default=2,
        ge=1,
        le=16,
        description=(
            "PyTorch CPU threads used by the standalone analyzer (env "
            "AUDIO_ANALYSIS_TORCH_THREADS). Keep this at or below the container CPU limit."
        ),
    )

    # Studio artist chat (S1-P2c): "interview your artist" - streamed replies, memory drafts.
    studio_chat_enabled: bool = Field(
        default=False,
        description=(
            "Separate kill switch for the studio artist chat (env STUDIO_CHAT_ENABLED). When "
            "false every chat and memory-draft route answers 404 and the chat sweep worker is not "
            "started. Only has effect together with STUDIO_ENABLED. When true, startup fails "
            "unless the chat model (see STUDIO_CHAT_MODEL) is a streaming registry entry."
        ),
    )
    studio_chat_model: str | None = Field(
        default=None,
        description=(
            "LLM_MODELS key that answers chat messages (env STUDIO_CHAT_MODEL); unset = "
            "LLM_DEFAULT_MODEL. The entry must have supports_streaming."
        ),
    )
    studio_chat_model_by_product: Annotated[dict[str, str], *JsonFromEnv] = Field(
        default_factory=dict,
        description=(
            "Optional product slug -> LLM_MODELS key (env STUDIO_CHAT_MODEL_BY_PRODUCT), e.g. "
            '{"synthara": "qwen"}; overrides STUDIO_CHAT_MODEL for that product. Same rule.'
        ),
    )
    studio_memory_draft_model: str | None = Field(
        default=None,
        description=(
            "LLM_MODELS key that writes memory drafts from a chat message (env "
            "STUDIO_MEMORY_DRAFT_MODEL); unset = LLM_DEFAULT_MODEL."
        ),
    )
    studio_chat_message_price: int = Field(
        default=1,
        ge=0,
        description=(
            "Tokens per user message, reserved when the message is sent and refunded in full when "
            "there is no reply (env STUDIO_CHAT_MESSAGE_PRICE). 0 writes no ledger rows."
        ),
    )
    studio_memory_draft_price: int = Field(
        default=1,
        ge=0,
        description="Tokens per memory draft (env STUDIO_MEMORY_DRAFT_PRICE); refunded on failure.",
    )
    studio_chat_max_output_tokens: int = Field(
        default=700,
        ge=64,
        le=4_000,
        description="Output-token limit of one chat reply; a longer reply is kept, truncated.",
    )
    studio_chat_reply_deadline_seconds: int = Field(
        default=120,
        ge=10,
        le=600,
        description="Wall-clock budget of one chat reply or memory draft once it starts.",
    )
    studio_chat_max_pending_per_user: int = Field(
        default=3,
        ge=1,
        le=50,
        description="Pending chat replies + memory drafts one user may have (429 chat_rate_limited).",
    )
    studio_chat_jobs_per_user_per_hour: int = Field(
        default=120,
        ge=1,
        le=100_000,
        description=(
            "User messages + memory drafts one user may have accepted per rolling hour, counted "
            "in the database from the studio usage ledger (429 chat_rate_limited; deleting a "
            "chat does not reset it)."
        ),
    )
    studio_chat_sweep_interval_seconds: int = Field(
        default=30, ge=5, le=600, description="Seconds between sweeps of orphaned pending replies."
    )
    studio_chat_shutdown_grace_seconds: int = Field(
        default=10,
        ge=1,
        le=120,
        description="How long shutdown waits for in-flight replies to be failed and refunded.",
    )

    # -------------------------------------------------------------------------
    # Suno link (a user's own suno.com account) - see docs/CONFIGURATION.md
    # -------------------------------------------------------------------------
    suno_link_enabled: bool = Field(
        default=False,
        description=(
            "Kill switch of the Suno link (env SUNO_LINK_ENABLED). When false every Suno route "
            "answers 404. Only has effect together with STUDIO_ENABLED. When true, startup fails "
            "unless the SUNO_* and EXTERNAL_TOKEN_* settings are complete."
        ),
    )
    suno_client_id: str = Field(
        default="", description="OAuth client id of this environment's registration with Suno."
    )
    suno_client_secret: SecretStr = Field(
        default=SecretStr(""), description="The registration's client secret. Never logged."
    )
    suno_redirect_uri: str = Field(
        default="",
        description=(
            "The callback registered with Suno, exactly, e.g. "
            "https://staging.synthara.app/v1/integrations/suno/callback (https)."
        ),
    )
    suno_auth_server_metadata_url: str = Field(
        default=(
            "https://studio-api-prod.suno.com/.well-known/oauth-authorization-server"
            "/api/v2/external/oauth"
        ),
        description="Suno's OAuth discovery document (RFC 8414). Read lazily, cached 24 h.",
    )
    suno_resource: str = Field(
        default="https://api.suno.com/mcp",
        description="OAuth resource indicator; it yields a token for api.suno.com.",
    )
    suno_api_base_url: str = Field(
        default="https://api.suno.com/v0", description="Base URL of Suno's REST API."
    )
    suno_mcp_url: str = Field(
        default="https://api.suno.com/mcp",
        description="Suno's MCP endpoint; songs are created there (two per call).",
    )
    suno_scopes: str = Field(
        default="api:v0 library:read download offline_access profile:read",
        description="Scopes requested when a user connects; must include SUNO_LINK_REQUIRED_SCOPES.",
    )
    suno_download_format: Literal["mp3", "wav"] = Field(
        default="wav",
        description=(
            "Preferred format for imported and kept Suno songs. Long songs fall back to MP3 "
            "before the download request when the estimated WAV exceeds AUDIO_UPLOAD_MAX_MB."
        ),
    )
    suno_download_host_suffixes: str = Field(
        default="",
        description=(
            "Comma-separated host suffixes a Suno download URL (and every redirect) may use, e.g. "
            "the host of the URL the spike's download returned. Required when the link is on."
        ),
    )
    suno_http_timeout_seconds: float = Field(
        default=20.0, gt=0, le=120, description="Timeout of each request to Suno."
    )
    suno_imports_per_user_per_hour: int = Field(
        default=30,
        ge=1,
        description=(
            "Suno song and cover imports one user may have accepted per rolling hour, counted in the database "
            "from the studio usage ledger (429 suno_import_limit)."
        ),
    )
    external_token_keys: Annotated[dict[str, SecretStr], *JsonFromEnv] = Field(
        default_factory=dict,
        description=(
            "Key ring of the tokens of connected accounts (env EXTERNAL_TOKEN_KEYS, a JSON "
            "object): key id (1-32 characters) -> base64 of 32 random bytes. Keep every key a "
            "stored token still uses."
        ),
    )
    external_token_active_key: str = Field(
        default="", description="The EXTERNAL_TOKEN_KEYS id new tokens are encrypted with."
    )

    # -------------------------------------------------------------------------
    # Suno generation (songs on the user's own Suno credits) - see docs/CONFIGURATION.md
    # -------------------------------------------------------------------------
    suno_generation_enabled: bool = Field(
        default=False,
        description=(
            "Kill switch of Suno generation (env SUNO_GENERATION_ENABLED). Only has effect "
            "together with SUNO_LINK_ENABLED and STUDIO_ENABLED; when off, every generation "
            "route answers 404 and the generation worker does not run."
        ),
    )
    suno_generate_scopes: str = Field(
        default=SUNO_SPEND_SCOPE,
        description=(
            "Scopes added to SUNO_SCOPES when a user connects with generation (they must include "
            "credits:spend). Only such a request asks for them."
        ),
    )
    suno_generations_per_user_per_hour: int = Field(
        default=20,
        ge=1,
        description=(
            "Generations one user may have accepted per rolling hour, counted in the database "
            "from the studio usage ledger (429 suno_generation_limit)."
        ),
    )
    suno_generations_active_per_user: int = Field(
        default=3,
        ge=1,
        description="Queued plus submitted generations one user may have (409 suno_generation_busy).",
    )
    suno_generation_worker_in_process: bool = Field(
        default=True,
        description=(
            "Run the generation worker in the API process. Turn off only when a standalone "
            "worker (python -m src.workers.suno_generation) runs: nothing else submits."
        ),
    )
    suno_generation_poll_interval_seconds: float = Field(
        default=3.0,
        gt=0,
        description="The worker's tick, and how often a submitted generation is polled.",
    )
    suno_generation_batch_size: int = Field(
        default=20,
        ge=1,
        description="Generations claimed per phase (submit, poll) per tick, processed together.",
    )
    suno_generation_submit_deadline_seconds: int = Field(
        default=600,
        ge=60,
        lt=86_400,
        description=(
            "A submit is retried only this long after the request was accepted. It must stay "
            "below the 24 hours Suno keeps an idempotency key, or a late retry would pay for a "
            "second generation."
        ),
    )
    suno_generation_deadline_seconds: int = Field(
        default=900,
        ge=120,
        description="A submitted generation whose songs have not settled this long after the "
        "submit fails suno_generation_timeout.",
    )

    # -------------------------------------------------------------------------
    # Background workers
    # -------------------------------------------------------------------------
    worker_mode: WorkerMode = Field(
        default=WorkerMode.all,
        description=(
            "Which in-process background workers this process runs. 'all' (default) starts "
            "every worker alongside the API. 'api_only' starts none — use for API-only "
            "Granian processes when workers run elsewhere."
        ),
    )

    # JWT Authentication Settings
    jwt_secret_key: str = Field(
        default="CHANGE_ME_IN_PRODUCTION_USE_STRONG_SECRET_KEY_256_BITS",
        description=(
            "Secret key for JWT signing. "
            'Generate with: python -c "import secrets; print(secrets.token_urlsafe(32))". '
            "Must be at least 32 bytes. No safe default — must be set explicitly."
        ),
    )
    jwt_algorithm: str = Field(
        default="HS256",
        description="JWT signing algorithm",
    )
    jwt_access_token_expire_minutes: int = Field(
        default=15,
        ge=1,
        le=60,
        description=(
            "Access token expiration in minutes. Still NOT raised in this release even "
            "though revocation now exists (issue #142, TokenRevocationService) — landing "
            "revocation makes a future raise defensible, but it's a separate decision with "
            "its own review. What revocation actually covers: auth_guard and "
            "content_auth_guard now reject a token whose `iat` predates the caller's most "
            "recent 'revoke all sessions' event (logout_all, change_password, "
            "deactivate_account — a Redis epoch key, TTL = max(this, content_cookie_ttl_hours)) "
            "or whose specific `jti` was denylisted by a single-device POST /v1/auth/logout "
            "(TTL = remaining token lifetime). This is fail-open: on Redis being unset or "
            "transiently unavailable, revocation silently degrades to the old refresh-token-"
            "only behavior rather than failing every request closed — see "
            "TokenRevocationService's docstring for why. It also carries full account "
            "capability (spend tokens, delete assets, change email). 15 minutes remains the "
            "containment window for a credential compromised between revocation checks — "
            "e.g. Redis down at the moment of theft."
        ),
    )
    jwt_refresh_token_expire_days: int = Field(
        default=7,
        ge=1,
        le=30,
        description="Refresh token expiration in days",
    )
    jwt_issuer: str | None = Field(
        default="apex-api",
        description="JWT issuer claim",
    )

    # Content cookie
    content_cookie_ttl_hours: int = Field(
        default=24,
        ge=1,
        le=168,
        description=(
            "TTL in hours for the content authentication cookie (apex_content). Default "
            "raised to 24h (bound raised to 168h = 7d, the refresh-token window) to survive "
            "a suspended PWA: with no API traffic there's no /v1/auth/refresh call to "
            "re-attach the cookie, so a short TTL ages out during suspension and every "
            "<img> the client fires on resume 401s before recovery can kick in. Unlike "
            "jwt_access_token_expire_minutes (see its docstring for why THAT stays short), "
            "raising this is safe: the content token is `type: 'content'` (structurally "
            "rejected by the access-token decoder), product-scoped, HttpOnly/Secure/"
            "SameSite=Lax/Path=/v1/content, and the content proxy still performs a full "
            "ownership check on every request — its blast radius is read access to the "
            "bearer's own media on one product, and for ADMIN/SUPERADMIN additionally the "
            "assets referenced by that product's feedback reports (audit-logged, "
            "GET /v1/content/feedback/{report_id}). clear_content_cookie on logout remains the "
            "revocation path."
        ),
    )
    content_cookie_name: str = Field(
        default="apex_content",
        description="Name of the content authentication cookie.",
    )

    @property
    def content_cookie_secure(self) -> bool:
        """Secure flag for the content cookie — disabled in debug/dev mode."""
        return not self.debug

    # Logging settings
    log_level: str = Field(
        default="INFO", description="Logging level (DEBUG, INFO, WARNING, ERROR)"
    )
    log_format: Literal["json", "console"] = Field(
        default="json",
        description="Log output format: 'json' for production, 'console' for development",
    )

    # Worker Settings
    token_cleanup_interval_seconds: int = Field(
        default=3600,
        ge=60,
        le=86400,
        description="Seconds between expired token cleanup runs.",
    )

    # Idempotency settings
    idempotency_key_ttl_hours: int = Field(
        default=24,
        ge=1,
        le=168,
        description="TTL in hours for idempotency key records before cleanup",
    )
    idempotency_processing_stale_seconds: int = Field(
        default=120,
        ge=10,
        description=(
            "Seconds a 'processing' idempotency record may sit unresolved before "
            "a retry with the same key is allowed to reclaim it — the owning "
            "request is presumed dead (process crash, poisoned session, etc.). "
            "Must exceed the worst-case legitimate submit time (ComfyUI queue + "
            "tunnel handshake, Stripe/NowPayments round trip). Below this "
            "threshold, a same-key retry gets 409 (a genuinely concurrent request)."
        ),
    )

    # Health check
    health_check_timeout_seconds: float = Field(
        default=15.0,
        ge=1.0,
        le=30.0,
        description=(
            "Per-component timeout in seconds for health checks. "
            "Must be > GPU probe timeout (10s) to avoid false timeouts on reconciler."
        ),
    )
    health_snapshot_interval_seconds: int = Field(
        default=60,
        ge=10,
        le=600,
        description=(
            "Interval in seconds between health snapshot persistence cycles. "
            "Each cycle: run all checks → write to DB → publish via Redis."
        ),
    )
    health_snapshot_retention_days: int = Field(
        default=30,
        ge=1,
        le=365,
        description="Days to retain health snapshots before cleanup.",
    )

    # Rate Limiting
    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis URL for rate limiting and pub/sub, e.g. redis://localhost:6379/0. "
            "When None, falls back to in-memory storage for rate limiting (single-process only) "
            "and SSE/pub-sub will not function. Recommended: set to redis://redis:6379/0 in "
            "production Docker environments."
        ),
    )
    redis_socket_connect_timeout_seconds: float = Field(
        default=0.25,
        gt=0,
        le=5.0,
        description=(
            "Redis TCP connect timeout. TokenRevocationService.is_revoked (issue #142 F4) "
            "runs on every authenticated request, so this must stay small — a hung connect "
            "attempt would otherwise turn the documented fail-open posture into fail-slow, "
            "stalling every request until the OS-level timeout."
        ),
    )
    redis_socket_timeout_seconds: float = Field(
        default=0.05,
        gt=0,
        le=5.0,
        description=(
            "Redis socket read/write timeout, same rationale as "
            "REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS. Combined with retry_on_timeout=False, a "
            "timeout fails straight into TokenRevocationService's fail-open branch instead of "
            "silently retrying. 50ms (issue #142 G3b) is roughly an order of magnitude of "
            "headroom over a healthy same-network Redis's MGET latency; a backend that "
            "genuinely needs more than that is already degraded, and failing open on it is "
            "the documented posture. Measure your actual Redis MGET p99 before raising it."
        ),
    )
    redis_health_check_interval_seconds: float = Field(
        default=30.0,
        gt=0,
        le=300.0,
        description=(
            "How often redis-py proactively PINGs idle pooled connections (issue #142 G3b) "
            "so a connection gone stale while unused is caught and replaced before it can "
            "produce a spurious TokenRevocationService failure mid-request."
        ),
    )
    redis_max_connections: int = Field(
        default=50,
        gt=0,
        le=1000,
        description=(
            "Upper bound on the shared Redis pool, which serves only short-lived operations "
            "(token revocation, SSE tickets, currency cache). 50 is ample "
            "because nothing holds a connection across requests - SSE subscriptions use "
            "REDIS_SSE_MAX_CONNECTIONS instead. Effective total per host is this value times "
            "ASGI_WORKERS; check against Redis maxclients before raising."
        ),
    )
    redis_operational_socket_connect_timeout_seconds: float = Field(
        default=0.5,
        gt=0,
        le=5.0,
        description=(
            "Redis TCP connect timeout for health checks and worker leader leases. "
            "This is a placeholder pending real latency_ms p99 data."
        ),
    )
    redis_operational_socket_timeout_seconds: float = Field(
        default=0.75,
        gt=0,
        le=5.0,
        description=(
            "Redis read/write timeout for health checks and worker leader leases. "
            "This is a placeholder pending real latency_ms p99 data."
        ),
    )
    redis_operational_max_connections: int = Field(
        default=20,
        gt=0,
        le=1000,
        description=(
            "Upper bound on the Redis pool dedicated to health checks and worker leader "
            "leases. This is a placeholder pending real latency_ms p99 data."
        ),
    )
    redis_sse_max_connections: int = Field(
        default=500,
        gt=0,
        le=10000,
        description=(
            "Upper bound on the SSE Redis pool. EventBus.subscribe holds one connection per "
            "connected client for the life of the stream, so this is the ceiling on "
            "concurrent SSE clients per process. Size it at expected peak concurrent "
            "streams plus headroom; effective total per host is this value times "
            "ASGI_WORKERS. Exhaustion surfaces as a failed SSE connection - it can no "
            "longer affect authentication or leader election."
        ),
    )
    trusted_ip_header: Literal["cf-connecting-ip", "x-forwarded-for", "none"] = Field(
        default="none",
        description=(
            "Header trusted for client-IP-based rate limiting. 'none' (default, dev) "
            "uses only the ASGI connection address — never a client-controlled header. "
            "'cf-connecting-ip' for Cloudflare-fronted deployments (CF strips/overwrites "
            "this header at the edge, so it's unforgeable provided the origin only "
            "accepts CF traffic). 'x-forwarded-for' for a generic reverse proxy — "
            "combine with trusted_proxy_hops and never trust the leftmost entry, which "
            "is client-controlled."
        ),
    )
    trusted_proxy_hops: int = Field(
        default=0,
        ge=0,
        description=(
            "Only used when trusted_ip_header='x-forwarded-for'. Number of trusted "
            "reverse-proxy hops — selects the X-Forwarded-For entry at position "
            "(count - 1 - trusted_proxy_hops), i.e. rightmost-minus-hops. 0 means "
            "trust the rightmost (last-appended) entry, which is the proxy closest "
            "to this service."
        ),
    )
    rate_limit_sse_ticket: str = Field(
        default="10/minute",
        description="SSE ticket issuance endpoint rate limit.",
    )

    # SSE settings
    sse_ticket_ttl_seconds: int = Field(
        default=30,
        ge=5,
        le=120,
        description="TTL for one-time SSE connection tickets.",
    )
    sse_heartbeat_interval: int = Field(
        default=15,
        ge=5,
        le=60,
        description="Seconds between SSE keepalive comments.",
    )
    rate_limit_register: str = Field(
        default="5/hour",
        description="Register endpoint rate limit.",
    )
    rate_limit_login: str = Field(
        default="10/minute",
        description="Login endpoint rate limit.",
    )
    rate_limit_forgot_password: str = Field(
        default="3/hour",
        description="Forgot-password endpoint rate limit.",
    )
    rate_limit_resend_verification: str = Field(
        default="3/hour",
        description="Resend-verification endpoint rate limit.",
    )
    rate_limit_content_cookie: str = Field(
        default="20/minute",
        description=(
            "Content cookie re-mint endpoint rate limit (POST /v1/auth/content-cookie). "
            "Authenticated (Bearer-only) so the limit can be looser than the "
            "unauthenticated auth endpoints — it exists to bound abuse of repeated "
            "cookie minting, not to gate a sensitive credential-issuing operation."
        ),
    )

    # --------------------------------------------------------------------------
    # Storage & External Services
    # --------------------------------------------------------------------------

    # Database settings
    database_url: str = Field(
        default="postgresql+asyncpg://apex:apex@localhost:5432/apex",
        description="PostgreSQL connection URL (async format)",
    )
    db_pool_size: int = Field(default=5, description="Database connection pool size")
    db_max_overflow: int = Field(default=10, description="Max overflow connections")
    db_echo: bool = Field(default=False, description="Echo SQL statements")

    # Cloudflare R2 settings
    r2_account_id: str = Field(
        default="",
        description="Cloudflare R2 account ID",
    )
    r2_access_key_id: str = Field(
        default="",
        description="R2 access key ID",
    )
    r2_secret_access_key: str = Field(
        default="",
        description="R2 secret access key",
    )
    r2_bucket_name: str = Field(
        default="apex-user-content",
        description="R2 bucket name for user content",
    )
    r2_public_assets_bucket: str | None = Field(
        default=None,
        description=(
            "Dedicated public R2 bucket for static assets (currency logos, etc.) — distinct "
            "from r2_bucket_name, which is the private, cookie-authenticated user-content "
            "bucket. Never make r2_bucket_name public; use this bucket for anything meant to "
            "be served directly. Both this and r2_public_assets_url_base must be set to "
            "enable logo caching."
        ),
    )
    r2_public_assets_url_base: str | None = Field(
        default=None,
        description=(
            "Public URL base (custom domain) fronting r2_public_assets_bucket. Both this and "
            "r2_public_assets_bucket must be set to enable logo caching."
        ),
    )

    content_url_ttl: int = Field(
        default=10800,
        ge=60,
        le=86400,
        description="Cache-Control max-age for content proxy responses (seconds).",
    )

    # Storage retention settings
    retention_days: int = Field(
        default=7,
        ge=1,
        le=90,
        description="Days to retain user content before cleanup",
    )
    content_cleanup_enabled: bool = Field(
        default=True,
        description="Enable the periodic content retention sweeper.",
    )
    content_cleanup_interval_seconds: int = Field(
        default=900,
        ge=60,
        le=86400,
        description="Seconds between content retention sweep runs.",
    )
    content_cleanup_batch_size: int = Field(
        default=500,
        ge=1,
        le=5000,
        description="Max expired rows fetched per sweep batch (per content type).",
    )
    content_cleanup_max_batches_per_run: int = Field(
        default=20,
        ge=1,
        le=200,
        description="Upper bound on batches drained in a single sweep run (backlog control).",
    )
    # Erasure of closed accounts
    account_erasure_enabled: bool = Field(
        default=True,
        description=(
            "Erase closed accounts. The privacy policy promises it, so switch it off only to stop "
            "a malfunction."
        ),
    )
    account_erasure_delay_days: int = Field(
        default=14,
        ge=1,
        le=25,
        description=(
            "Days between closing an account and erasing it. The policy promises 30 at most; the "
            "rest is time to notice and fix a failed erasure."
        ),
    )
    account_erasure_interval_seconds: int = Field(
        default=3600,
        ge=60,
        le=86400,
        description="Seconds between erasure runs.",
    )
    max_upload_size_mb: int = Field(
        default=20,
        ge=1,
        le=100,
        description="Maximum upload file size in MB (images and videos)",
    )
    audio_upload_max_mb: int = Field(
        default=80,
        ge=1,
        le=94,
        description=(
            "Maximum audio upload size in MiB. At most 94 so the request body including multipart "
            "slack stays under Cloudflare's 100 MB request cap."
        ),
    )
    media_ingest_provider_video_max_mb: int = Field(
        default=200,
        ge=20,
        le=1000,
        description=(
            "Byte budget (MB) for videos generated by remote providers (Grok, Wan) during "
            "materialization. Independent of MAX_UPLOAD_SIZE_MB, which governs user uploads."
        ),
    )
    image_max_input_megapixels: float = Field(
        default=100.0,
        gt=0,
        description=(
            "Maximum decoded pixel count (in megapixels) for input images, "
            "enforced before full decode in image_normalization.py. Guards "
            "against decompression-bomb uploads and i2i remix inputs."
        ),
    )
    media_ingest_image_concurrency: int = Field(
        default=4,
        ge=1,
        le=32,
        description="Per-process concurrent image preparation limit.",
    )
    media_ingest_video_concurrency: int = Field(
        default=2,
        ge=1,
        le=16,
        description="Per-process concurrent video preparation limit.",
    )
    media_ingest_admission_wait_seconds: float = Field(
        default=10.0,
        gt=0,
        le=120,
        description="Maximum wait for a process-local media preparation slot.",
    )
    media_ingest_stage_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        le=300,
        description="Maximum wall-clock duration of one ffprobe/ffmpeg stage.",
    )
    media_ingest_video_deadline_seconds: float = Field(
        default=90.0,
        gt=0,
        le=600,
        description="End-to-end video preparation deadline, including sampling.",
    )
    media_ingest_video_max_frames: int = Field(
        default=60,
        ge=1,
        le=60,
        description="Maximum decoded video frames retained for PDQ sampling.",
    )
    media_ingest_video_max_edge: int = Field(
        default=512,
        ge=1,
        le=512,
        description="Maximum edge of square-pixel video frames passed to PDQ.",
    )
    media_ingest_max_animation_frames: int = Field(
        default=100,
        ge=1,
        le=1000,
        description="Maximum preserved APNG/WebP animation frames accepted at ingest.",
    )
    media_video_max_duration_seconds: int = Field(
        default=300,
        ge=1,
        le=3600,
        description="Maximum accepted duration for user-uploaded videos (seconds).",
    )

    # Email
    resend_api_key: str = Field(
        default="",
        description=(
            "Resend API key (re_...). "
            "When empty, LogEmailService is used — emails are logged to stdout only."
        ),
    )
    email_from_address: str = Field(
        default="noreply@apex.ai",
        description="Sender email address. Must be verified in your Resend dashboard.",
    )
    email_send_timeout_seconds: int = Field(
        default=10,
        gt=0,
        le=60,
        description="Timeout (seconds) for each Resend API request when sending email.",
    )

    # -------------------------------------------------------------------------
    # Billing & Payment settings
    # -------------------------------------------------------------------------

    # Billing & Payment settings
    grok_moderation_billing_policy: Literal["charge", "refund"] = Field(
        default="charge",
        description="Policy for Grok moderation: 'charge' or 'refund'",
    )
    grok_undelivered_output_billing_policy: Literal["charge", "refund"] = Field(
        default="charge",
        description=(
            "Policy for Grok OUTPUT_NOT_DELIVERED failures (content generated but not "
            "fetchable via URL/base64): 'charge' or 'refund'"
        ),
    )

    wan_moderation_billing_policy: Literal["charge", "refund"] = Field(
        default="refund",
        description="Policy for Wan moderation rejections: Model Studio bills successful tasks only.",
    )
    wan_undelivered_output_billing_policy: Literal["charge", "refund"] = Field(
        default="charge",
        description=(
            "Policy for Wan OUTPUT_NOT_DELIVERED failures: the task succeeded upstream "
            "(we were billed) but our download failed."
        ),
    )

    # Stripe (legacy single-product — kept for backward compatibility)
    stripe_secret_key: str = Field(
        default="",
        description="Stripe secret API key (legacy). Prefer per-product keys.",
    )
    stripe_webhook_secret: str = Field(
        default="",
        description="Stripe webhook endpoint signing secret (legacy). Prefer per-product keys.",
    )

    # Per-product Stripe keys
    stripe_secret_key_vex: str | None = Field(
        default=None,
        description="Stripe secret key for Vex",
    )
    stripe_webhook_secret_vex: str | None = Field(
        default=None,
        description="Stripe webhook secret for Vex",
    )
    stripe_publishable_key_vex: str | None = Field(
        default=None,
        description="Stripe publishable key for Vex",
    )
    stripe_secret_key_synthara: str | None = Field(
        default=None,
        description="Stripe secret key for Synthara",
    )
    stripe_webhook_secret_synthara: str | None = Field(
        default=None,
        description="Stripe webhook secret for Synthara",
    )
    stripe_publishable_key_synthara: str | None = Field(
        default=None,
        description="Stripe publishable key for Synthara",
    )

    # NowPayments (legacy single-product — kept for backward compatibility)
    nowpayments_api_key: str = Field(
        default="",
        description="NowPayments API key (legacy). Prefer per-product keys.",
    )
    nowpayments_ipn_secret: str = Field(
        default="",
        description="NowPayments IPN HMAC secret (legacy). Prefer per-product keys.",
    )
    nowpayments_api_base: str = Field(
        default="https://api.nowpayments.io",
        description="NowPayments API base URL; override to use the sandbox.",
    )
    nowpayments_ipn_callback_url: OptionalNonBlankStr = Field(
        default=None,
        description=(
            "Absolute public URL of this environment's NowPayments IPN endpoint, e.g. "
            "https://api.example.com/v1/billing/webhooks/nowpayments. Required for "
            "NowPayments charges; passed per-invoice so environments sharing one "
            "NowPayments account each receive their own IPNs."
        ),
    )

    # Per-product NowPayments keys (vex-domain.com only — crypto payments for consumers)
    nowpayments_api_key_vex: str | None = Field(
        default=None,
        description="NowPayments API key for Vex",
    )
    nowpayments_ipn_secret_vex: str | None = Field(
        default=None,
        description="NowPayments IPN HMAC secret for Vex",
    )

    # Stripe Checkout redirect paths — appended to a product's ProductConfig.frontend_origin.
    # Kept as settings (not hardcoded) so ops can repoint them without a backend deploy.
    stripe_checkout_success_path: str = Field(
        default="/billing?success=true",
        description="Path+query appended to frontend_origin for the Stripe success redirect.",
    )
    stripe_checkout_cancel_path: str = Field(
        default="/billing?cancelled=true",
        description="Path+query appended to frontend_origin for the Stripe cancel redirect.",
    )

    # Tiered free-amount top-up
    billing_pricing_tiers: dict[int, int] = Field(
        default={10: 0, 50: 0, 100: 5, 250: 10},
        description=(
            "Top-up discount tiers: threshold_usd -> discount_pct. An amount qualifies for "
            "the highest threshold at or below it. Env: BILLING_PRICING_TIERS as a JSON "
            'object, e.g. \'{"10":0,"50":0,"100":5,"250":10}\'.'
        ),
    )
    billing_tokens_per_usd: int = Field(
        default=100,
        gt=0,
        description=(
            "Tokens granted per USD of credits (pre-discount), derived from the former "
            "starter package rate (1,000 tokens / $9.99 ~= 100)."
        ),
    )
    billing_min_topup_usd: int = Field(
        default=5,
        gt=0,
        description="Minimum top-up amount in whole USD.",
    )
    billing_max_topup_usd: int = Field(
        default=10_000,
        gt=0,
        description="Maximum top-up amount in whole USD.",
    )

    # --- Payment Currency Catalog Sync ---
    payment_currency_sync_interval_seconds: int = Field(
        default=10800,
        ge=300,
        le=86400,
        description=(
            "Seconds between periodic payment currency catalog syncs (merchant/coins "
            "+ full-currencies + logo caching). Default 3h matches how rarely a "
            "NowPayments dashboard's enabled-currency list actually changes; also "
            "triggerable on-demand via POST /v1/admin/payments/currencies/refresh."
        ),
    )

    # -------------------------------------------------------------------------
    # Branding & Product Segmentation Settings
    # -------------------------------------------------------------------------

    # Branding
    support_email: str = Field(
        default="support@apex.ai",
        description="Support email address shown in transactional emails.",
    )

    # Product
    served_products: Annotated[frozenset[Product], *JsonListFromEnv] = Field(
        default=frozenset(PRODUCT_REGISTRY),
        min_length=1,
        description=(
            "Products this deployment serves (env SERVED_PRODUCTS, a JSON array; blank = all). "
            "A request for any other product is refused as unknown, and only served products need "
            "legal documents, CORS origins and MCP endpoints."
        ),
    )
    default_product: str = Field(
        default="vex",
        description="Default product slug for localhost/dev requests. Must be a served product.",
    )

    # Per-product app URLs (for email links)
    app_url_vex: str = Field(
        default="https://vex.pics",
        description="Base URL for Vex frontend (used in email links).",
    )
    app_url_synthara: str = Field(
        default="https://synthara.app",
        description="Base URL for Synthara frontend (used in email links).",
    )

    # -------------------------------------------------------------------------
    # OAuth login (per-product clients — see ProductConfig.oauth_clients)
    # -------------------------------------------------------------------------

    google_oauth_client_id_vex: str | None = Field(
        default=None,
        description="Google OAuth (Web application) client ID for vex.",
    )
    google_oauth_client_secret_vex: SecretStr | None = Field(
        default=None,
        description="Google OAuth client secret for vex. Secrets/env only.",
    )
    google_oauth_client_id_synthara: str | None = Field(
        default=None,
        description="Google OAuth (Web application) client ID for Synthara.",
    )
    google_oauth_client_secret_synthara: SecretStr | None = Field(
        default=None,
        description="Google OAuth client secret for Synthara. Secrets/env only.",
    )
    api_public_url_vex: str | None = Field(
        default=None,
        description=(
            "Public origin of THIS API for vex (scheme+host, no trailing slash), e.g. "
            "https://api.example.com. Used ONLY to build the OAuth redirect_uri — never "
            "derived from request headers. Required when a vex OAuth client is configured."
        ),
    )
    api_public_url_synthara: str | None = Field(
        default=None,
        description=(
            "Public origin of THIS API for Synthara (scheme+host, no trailing slash). "
            "Required when a Synthara OAuth client is configured."
        ),
    )
    oauth_frontend_callback_path: str = Field(
        default="/auth/callback",
        description="Frontend path the OAuth callback 302s to (fragment carries the result).",
    )
    oauth_flow_ttl_seconds: int = Field(
        default=600,
        ge=60,
        le=1800,
        description="TTL of a pending authorize→callback flow (state/nonce/PKCE verifier).",
    )
    oauth_handoff_ttl_seconds: int = Field(
        default=60,
        ge=10,
        le=300,
        description="TTL of the one-time login handoff code redeemed at /oauth/exchange.",
    )
    oauth_signup_ticket_ttl_seconds: int = Field(
        default=900,
        ge=60,
        le=3600,
        description="TTL of a pending OAuth signup ticket.",
    )
    oauth_jwks_cache_ttl_seconds: int = Field(
        default=3600,
        ge=60,
        description="How long fetched provider JWKS signing keys are cached.",
    )
    oauth_http_timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        description="Timeout for OAuth provider HTTP calls (token endpoint, JWKS).",
    )
    rate_limit_oauth_authorize: str = Field(
        default="20/minute",
        description="Rate limit for GET /v1/auth/oauth/{provider}/authorize and /callback.",
    )
    rate_limit_oauth_exchange: str = Field(
        default="20/minute",
        description="Rate limit for POST /v1/auth/oauth/exchange and /signup-info.",
    )
    rate_limit_oauth_complete_signup: str = Field(
        default="5/hour",
        description="Rate limit for POST /v1/auth/oauth/complete-signup (parity with register).",
    )
    rate_limit_feedback: str = Field(
        default="10/hour",
        description="Feedback submission endpoint rate limit (POST /v1/feedback), per client IP.",
    )

    # -------------------------------------------------------------------------
    # MCP server and its OAuth authorization server (docs/contracts/mcp-connect-contract.md)
    # -------------------------------------------------------------------------

    mcp_enabled: bool = Field(
        default=False,
        description=(
            "Serve the MCP endpoint and its OAuth server for products with the 'mcp' feature. "
            "Needs API_PUBLIC_URL_{PRODUCT} for each of them, and REDIS_URL."
        ),
    )
    mcp_access_token_ttl_seconds: int = Field(
        default=3600,
        ge=60,
        le=86400,
        description="Lifetime of an MCP access token.",
    )
    mcp_refresh_token_ttl_days: int = Field(
        default=30,
        ge=1,
        le=365,
        description="Lifetime of an MCP refresh token; each rotation starts it again.",
    )
    mcp_authorization_code_ttl_seconds: int = Field(
        default=60,
        ge=10,
        le=600,
        description="Lifetime of a single-use authorization code.",
    )
    mcp_authorization_request_ttl_seconds: int = Field(
        default=600,
        ge=60,
        le=3600,
        description="How long an authorization request waits for the user's decision.",
    )
    mcp_unused_client_ttl_hours: int = Field(
        default=24,
        ge=1,
        description="A registered client that was never authorized is deleted after this long.",
    )
    mcp_max_unused_clients: int = Field(
        default=10000,
        ge=1,
        description=(
            "Maximum number of registered MCP clients that have never been authorized; "
            "registration pauses at capacity until the 24-hour sweep frees space."
        ),
    )
    mcp_revoked_grant_retention_days: int = Field(
        default=30,
        ge=1,
        description="A revoked grant is deleted after this long.",
    )
    mcp_sweep_interval_seconds: int = Field(
        default=3600,
        ge=60,
        le=86400,
        description="Seconds between MCP OAuth clean-up runs.",
    )
    mcp_consent_frontend_path: str = Field(
        default="/connect/authorize",
        pattern=r"^/[^?#]*$",
        description="Frontend path of the consent page, under the product's APP_URL.",
    )
    mcp_allowed_origins: Annotated[list[str], *JsonListFromEnv] = Field(
        default_factory=list,
        description=(
            "Opt-in browser origins allowed on /mcp and MCP OAuth endpoints (env "
            "MCP_ALLOWED_ORIGINS, a JSON array). Must be bare HTTPS origins, or "
            "http://localhost / http://127.0.0.1 origins with DEBUG."
        ),
    )
    rate_limit_mcp_register: str = Field(
        default="300/hour",
        description=(
            "Rate limit for POST /oauth/register per client IP as seen through "
            "TRUSTED_IP_HEADER; server-side clients share platform egress IPs across users."
        ),
    )
    rate_limit_mcp_authorize: str = Field(
        default="30/minute",
        description="Rate limit for GET /oauth/authorize, per client IP.",
    )
    rate_limit_mcp_token: str = Field(
        default="600/minute",
        description=(
            "Rate limit for POST /oauth/token and /oauth/revoke per client IP as seen through "
            "TRUSTED_IP_HEADER; server-side clients share platform egress IPs across users."
        ),
    )
    rate_limit_mcp_tools: str = Field(
        default="120/minute",
        description="Per-grant rate limit for read-only MCP tool calls.",
    )

    # -------------------------------------------------------------------------
    # Aisha Job Poller
    # -------------------------------------------------------------------------

    aisha_poller_enabled: bool = Field(
        default=True,
        description=(
            "Enable the Aisha job polling worker. Set to false to disable polling "
            "(useful for tests and ops kill-switch)."
        ),
    )
    aisha_poller_tick_interval_seconds: float = Field(
        default=1.0,
        ge=0.1,
        le=60.0,
        description="Seconds between poller ticks.",
    )
    aisha_poller_max_concurrent_polls: int = Field(
        default=16,
        ge=1,
        le=256,
        description="Maximum concurrent ComfyUI polls per tick.",
    )
    aisha_poller_job_age_warning_seconds: int = Field(
        default=300,
        ge=30,
        description="Log a warning if a job has been running longer than this.",
    )
    aisha_poller_job_age_timeout_seconds: int = Field(
        default=1800,
        ge=60,
        description="Mark a job FAILED if it has been running longer than this.",
    )
    aisha_poller_comfyui_request_timeout_seconds: float = Field(
        default=5.0,
        ge=1.0,
        le=30.0,
        description="Per-request timeout for ComfyUI API calls from the poller.",
    )

    # -------------------------------------------------------------------------
    # Web Push Notifications
    # -------------------------------------------------------------------------

    vapid_public_key: str | None = Field(
        default=None,
        description=(
            "VAPID public key (base64url, uncompressed EC point) for Web Push. "
            "Generate with tools/generate_vapid_keys.py. Push is enabled only when "
            "this, vapid_private_key, and vapid_subject are all set AND redis_url "
            "is configured."
        ),
    )
    vapid_private_key: str | None = Field(
        default=None,
        description=(
            "VAPID private key (base64url, raw 32-byte scalar) for Web Push. "
            "Never commit this value — generate with tools/generate_vapid_keys.py "
            "and set via environment/secrets only."
        ),
    )
    vapid_subject: str | None = Field(
        default=None,
        description=(
            "VAPID 'sub' claim identifying the sending application, e.g. "
            "'mailto:ops@apex.ai'. Required by the Web Push protocol so push "
            "services can contact the operator about a misbehaving sender."
        ),
    )
    push_broadcast_concurrency: int = Field(
        default=10,
        ge=1,
        le=100,
        description="Max concurrent Web Push sends per broadcast fan-out batch.",
    )

    # -------------------------------------------------------------------------
    # Telegram Ops Notifications
    # -------------------------------------------------------------------------

    telegram_bot_token: SecretStr | None = Field(
        default=None,
        description=(
            "Telegram bot token from @BotFather. Telegram ops notifications are "
            "enabled only when this AND redis_url are set — see telegram_enabled."
        ),
    )
    telegram_link_token_ttl_seconds: int = Field(
        default=900,
        ge=60,
        le=3600,
        description="How long a Telegram deep-link token stays valid before expiring.",
    )
    telegram_send_timeout_seconds: float = Field(
        default=10.0,
        ge=1.0,
        le=60.0,
        description="Per-request timeout for Telegram Bot API sendMessage/getMe calls.",
    )
    telegram_poll_timeout_seconds: int = Field(
        default=25,
        ge=5,
        le=50,
        description="Long-poll timeout (seconds) for the Telegram getUpdates link poller.",
    )

    # -------------------------------------------------------------------------
    # Validators
    # -------------------------------------------------------------------------

    @model_validator(mode="after")
    def validate_provisioning_bootstrap_settings(self) -> "Settings":
        """Validate the script ref and callback origin independently (S6).

        The two checks below are gated on separate conditions, not on each
        other: the ref check runs whenever a ref is configured, and the URL
        check runs whenever the GPU provisioning stack looks configured at
        all (a ref OR a callback URL is set) — never only when the *other*
        field happens to be set too. Previously the URL check was nested
        inside `if ref:`, so `apex_callback_url` alone — set with no
        `provisioning_script_ref` (a real, reachable misconfiguration; that
        field is used by every node callback, not just bootstrap-script
        delivery) — went completely unvalidated and unnormalized at startup,
        surfacing only much later via the runtime check in
        `GpuSessionService.start_session`. Local dev, where both fields
        legitimately default to empty, still skips both checks.

        A GitHub credential is required in the same branch. This replaces the
        compose-level ``:?`` guard on ``AI_BUNDLES_GITHUB_TOKEN`` (a PAT-only
        check that rejected App-only deployments), so every deployment gets it.
        """
        if self.provisioning_script_dev_ref is not None:
            validate_dev_ref_is_route_safe(self.provisioning_script_dev_ref)

        ref = self.provisioning_script_ref
        if ref:
            is_immutable = bool(PROVISIONING_REF_PATTERN.fullmatch(ref))
            is_allowed_dev_ref = (
                self.environment != "production"
                and self.provisioning_script_dev_ref is not None
                and ref == self.provisioning_script_dev_ref
            )
            if not is_immutable and not is_allowed_dev_ref:
                raise ValueError(
                    "provisioning_script_ref must be a release tag/full commit SHA, or equal "
                    "provisioning_script_dev_ref outside production"
                )
            # Only a vX.Y.Z tag can be ordered; a SHA or the dev ref never reaches int().
            if ref.startswith("v") and is_immutable:
                version = tuple(int(part) for part in ref[1:].split("."))
                if version < MIN_PROVISIONING_SCRIPT_TAG:
                    raise ValueError(
                        "provisioning_script_ref "
                        f"{ref} is older than v{'.'.join(map(str, MIN_PROVISIONING_SCRIPT_TAG))}: "
                        "Apex no longer sends ACS_GITHUB_TOKEN, and older aisha scripts "
                        "cannot fetch a GitHub token from Apex"
                    )

        gpu_stack_configured = bool(ref) or bool(self.apex_callback_url)
        if gpu_stack_configured:
            normalized_url = normalize_apex_callback_url(self.apex_callback_url)
            if normalized_url is None:
                raise ValueError(
                    "apex_callback_url must be a non-empty absolute http(s) origin without a "
                    "path, query, fragment, or userinfo"
                )
            self.apex_callback_url = normalized_url

            if self.github_auth_mode is GitHubAuthMode.none:
                raise ValueError(
                    "GPU provisioning is configured (provisioning_script_ref or "
                    "apex_callback_url is set) but no GitHub credential is: set "
                    "AI_BUNDLES_GITHUB_TOKEN, or GITHUB_APP_ID, GITHUB_APP_INSTALLATION_ID "
                    "and GITHUB_APP_PRIVATE_KEY_B64"
                )

        return self

    @model_validator(mode="after")
    def validate_github_app_settings(self) -> "Settings":
        """GitHub App config is all-or-none; when set, key and repo URLs must be usable.

        Error text names variables only — never a value (the private key included).
        """
        key = self.github_app_private_key_b64
        app_vars = {
            "GITHUB_APP_ID": self.github_app_id is not None,
            "GITHUB_APP_INSTALLATION_ID": self.github_app_installation_id is not None,
            "GITHUB_APP_PRIVATE_KEY_B64": key is not None,
        }
        if not any(app_vars.values()):
            return self
        missing = [name for name, is_set in app_vars.items() if not is_set]
        if missing or key is None:  # `key is None` is implied by `missing`; it narrows for mypy
            raise ValueError(
                "GitHub App config is partial: GITHUB_APP_ID, GITHUB_APP_INSTALLATION_ID and "
                f"GITHUB_APP_PRIVATE_KEY_B64 must be set together (missing: {', '.join(missing)})"
            )

        _decode_github_app_private_key(key.get_secret_value())

        repos = [
            parse_github_repo_url(url) for url in (self.aisha_repo_url, self.ai_bundles_repo_url)
        ]
        if None in repos:
            raise ValueError(
                "GitHub App mode requires aisha_repo_url and ai_bundles_repo_url to be "
                "https://github.com/{owner}/{repo}[.git] URLs"
            )
        if len({repo[0] for repo in repos if repo is not None}) != 1:
            raise ValueError(
                "GitHub App mode requires aisha_repo_url and ai_bundles_repo_url to share one "
                "owner (a single installation token covers one owner)"
            )
        return self

    @model_validator(mode="after")
    def validate_credit_warning_thresholds(self) -> "Settings":
        """Assert critical threshold is strictly below warning threshold."""
        if self.gpu_session_credit_critical_minutes >= self.gpu_session_credit_warning_minutes:
            raise ValueError(
                "gpu_session_credit_critical_minutes must be less than "
                "gpu_session_credit_warning_minutes "
                f"(got critical={self.gpu_session_credit_critical_minutes}, "
                f"warning={self.gpu_session_credit_warning_minutes})"
            )
        return self

    @model_validator(mode="after")
    def validate_jwt_secret_key(self) -> "Settings":
        """Reject insecure JWT secret keys at startup.

        Prevents the service from running with the shipped placeholder value
        or any key that is too short to provide adequate security.

        Raises:
            ValueError: If the key is a known placeholder or shorter than
                        _MIN_JWT_SECRET_BYTES bytes.
        """
        key = self.jwt_secret_key

        if key in _INSECURE_JWT_DEFAULTS:
            raise ValueError(
                "JWT_SECRET_KEY is set to an insecure placeholder. "
                "Generate a strong key with:\n"
                '  python -c "import secrets; print(secrets.token_urlsafe(32))"\n'
                "and set it in your .env file or environment."
            )

        if len(key.encode()) < _MIN_JWT_SECRET_BYTES:
            raise ValueError(
                f"JWT_SECRET_KEY must be at least {_MIN_JWT_SECRET_BYTES} bytes "
                f"(got {len(key.encode())} bytes). "
                "Generate a strong key with:\n"
                '  python -c "import secrets; print(secrets.token_urlsafe(32))"'
            )

        return self

    @model_validator(mode="after")
    def validate_multi_worker_requires_redis(self) -> "Settings":
        """Reject asgi_workers > 1 without Redis unless workers are disabled.

        Multiple Granian processes each start every worker loop; without Redis
        there is no leader election, so every process would double-provision
        GPU nodes, double-poll jobs, etc. WORKER_MODE=api_only sidesteps this
        entirely by not starting any worker loop.
        """
        if self.asgi_workers > 1 and self.worker_mode is WorkerMode.all and self.redis_url is None:
            raise ValueError(
                "asgi_workers > 1 requires REDIS_URL for worker leader election, "
                "or set WORKER_MODE=api_only"
            )
        return self

    @model_validator(mode="after")
    def validate_node_cooldown_thresholds(self) -> "Settings":
        """Assert the base cooldown never exceeds the cap.

        Equal base/max is allowed and degrades the escalating TTL to a fixed one
        (see node_cooldown_base_minutes description) — only base > max is rejected.
        """
        if self.node_cooldown_base_minutes > self.node_cooldown_max_minutes:
            raise ValueError(
                "node_cooldown_base_minutes must be <= node_cooldown_max_minutes "
                f"(got base={self.node_cooldown_base_minutes}, "
                f"max={self.node_cooldown_max_minutes})"
            )
        return self

    @model_validator(mode="after")
    def validate_media_ingest_video_budget(self) -> "Settings":
        """Keep one video preparation budget inside every provider's owned lease.

        The finalizer also needs download, thumbnails, storage and database
        time, so preparation may consume at most three quarters of each lease.
        """
        leases = {
            "Grok": (
                "grok_video_finalization_lease_seconds",
                self.grok_video_finalization_lease_seconds,
            ),
            "Wan": (
                "wan_video_finalization_lease_seconds",
                self.wan_video_finalization_lease_seconds,
            ),
        }
        for label, (field_name, lease) in leases.items():
            if self.media_ingest_video_deadline_seconds * 4 > lease * 3:
                raise ValueError(
                    f"media_ingest_video_deadline_seconds must leave {label} finalization lease "
                    f"headroom (deadline <= 75% of {field_name})"
                )
        return self

    @model_validator(mode="after")
    def validate_provider_video_budget(self) -> "Settings":
        """Provider outputs must never have a smaller byte budget than user uploads."""
        if self.media_ingest_provider_video_max_mb < self.max_upload_size_mb:
            raise ValueError(
                "media_ingest_provider_video_max_mb must be >= max_upload_size_mb "
                f"(got {self.media_ingest_provider_video_max_mb} < {self.max_upload_size_mb})"
            )
        return self

    @model_validator(mode="after")
    def validate_model_studio_base_url(self) -> "Settings":
        """Reject a base URL that is not a bare https origin (no path, no trailing slash)."""
        if not self.model_studio_base_url:
            return self
        parsed = urlparse(self.model_studio_base_url)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.path
            or parsed.params
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "model_studio_base_url must be an https origin with no path or trailing slash "
                "(e.g. https://<workspace>.ap-southeast-1.maas.aliyuncs.com)"
            )
        return self

    @model_validator(mode="after")
    def validate_nowpayments_ipn_callback_url(self) -> "Settings":
        """Reject a malformed NowPayments IPN callback URL at startup (D3).

        Must be an absolute URL with a scheme and netloc. http:// is permitted
        (not just https://) only to allow local-dev tunnels/hosts explicitly
        configured that way.
        """
        if self.nowpayments_ipn_callback_url is not None:
            parsed = urlparse(self.nowpayments_ipn_callback_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError(
                    "nowpayments_ipn_callback_url must be an absolute URL with an "
                    f"http:// or https:// scheme (got {self.nowpayments_ipn_callback_url!r})"
                )
        return self

    @model_validator(mode="after")
    def validate_default_product_is_served(self) -> "Settings":
        """The container health check calls localhost, which resolves to the default product."""
        if self.default_product not in self.served_products:
            raise ValueError("default_product must be one of served_products")
        return self

    @model_validator(mode="after")
    def validate_oauth_config(self) -> "Settings":
        """Fail loud on a half-configured OAuth client (per product, per provider).

        Driven by ``ProductConfig.oauth_clients`` so the env-var names have a
        single source of truth. A client id without its secret (or vice
        versa) is a deploy mistake, not "disabled"; a configured client also
        needs the API's public origin (for the redirect_uri) and Redis (for
        the single-use flow state).
        """
        for product in PRODUCT_REGISTRY.values():
            for client in product.oauth_clients:
                client_id = getattr(self, client.client_id_env)
                client_secret = getattr(self, client.client_secret_env)
                label = f"{client.provider.value} OAuth client for product {product.slug!r}"
                if bool(client_id) != bool(client_secret):
                    raise ValueError(
                        f"{label}: {client.client_id_env.upper()} and "
                        f"{client.client_secret_env.upper()} must be set together"
                    )
                if not client_id:
                    continue
                api_url = self.api_public_url_for(product.slug)
                if not api_url:
                    raise ValueError(
                        f"{label} is configured but API_PUBLIC_URL_{product.slug.upper()} "
                        "is not set (needed to build the redirect_uri)"
                    )
                parsed = urlparse(api_url)
                if (
                    parsed.scheme not in {"http", "https"}
                    or not parsed.netloc
                    or parsed.path
                    or parsed.query
                    or parsed.fragment
                ):
                    raise ValueError(
                        f"API_PUBLIC_URL_{product.slug.upper()} must be a bare origin "
                        f"(scheme+host, no path or trailing slash); got {api_url!r}"
                    )
                if self.redis_url is None:
                    raise ValueError(f"{label} is configured but REDIS_URL is not set")
        return self

    @model_validator(mode="after")
    def validate_mcp_config(self) -> "Settings":
        """Validate configured browser origins, and MCP endpoints when MCP is enabled.

        The issuer and resource of the OAuth server come from ``API_PUBLIC_URL_{PRODUCT}``
        alone, so it must be there, exact, for every product that has the ``mcp`` feature.
        """
        try:
            parse_rate_limit_rule(self.rate_limit_mcp_tools)
        except ValueError as exc:
            raise ValueError("RATE_LIMIT_MCP_TOOLS must be a valid limits rate expression") from exc
        if self.mcp_allowed_origins:
            self.mcp_allowed_origins = normalize_allowed_origins(
                self.mcp_allowed_origins, debug=self.debug
            )
        if not self.mcp_enabled:
            return self
        for product in self.served_product_configs:
            if not product.has_feature(MCP_FEATURE):
                continue
            name = f"API_PUBLIC_URL_{product.slug.upper()}"
            url = self.api_public_url_for(product.slug)
            if not url:
                raise ValueError(
                    f"MCP_ENABLED is on and product {product.slug!r} has the mcp feature, "
                    f"but {name} is not set"
                )
            if not is_public_origin(url, allow_localhost_http=self.debug):
                raise ValueError(
                    f"{name} must be a bare https origin without a path or trailing slash "
                    "(http only for localhost with DEBUG)"
                )
        if self.redis_url is None:
            raise ValueError("MCP_ENABLED requires REDIS_URL")
        return self

    @model_validator(mode="after")
    def validate_llm_registry_shape(self) -> "Settings":
        """Fail loud on a malformed ``LLM_MODELS``, whatever feature is switched on.

        The shape is checked whenever the registry is non-empty, so a typo is found at boot and not
        the day a feature is enabled. API keys are *not* looked up here (see ``llm_required``), and
        messages name the setting and never an environment value.
        """
        if entries := self.llm_model_entries():
            validate_model_entries(entries)
        return self

    @model_validator(mode="after")
    def validate_studio_runs(self) -> "Settings":
        """Fail loud on an unusable studio run configuration - before any worker starts.

        Checked only when ``STUDIO_RUNS_ENABLED`` is on, so a disabled feature never blocks boot.
        A feature that is on needs a usable registry: ``LLM_MODELS`` non-empty, ``LLM_DEFAULT_MODEL``
        and every ``STUDIO_LLM_MODEL_BY_KIND`` value one of its keys. Messages name the setting and
        never an environment value (the API key itself is looked up when the registry is built,
        see ``src/llm/registry.py``).
        """
        # Existing deployments can supply a prices map from before Storyboard / ShotPrompt / Promo existed.
        self.studio_run_prices.setdefault(StudioRunKind.STORYBOARD, 1)
        self.studio_run_prices.setdefault(StudioRunKind.SHOT_PROMPT, 1)
        self.studio_run_prices.setdefault(StudioRunKind.PROMO, 1)
        if missing_prices := set(StudioRunKind) - self.studio_run_prices.keys():
            raise ValueError(
                "studio_run_prices must price every run kind (missing: "
                + ", ".join(sorted(kind.value for kind in missing_prices))
                + ")"
            )
        if not self.studio_runs_enabled:
            return self
        entries = self.llm_model_entries()
        if not entries:
            raise ValueError("llm_models must not be empty when studio_runs_enabled is on")
        try:
            validate_model_entries(entries, default_key=self.llm_default_model)
            for kind, key in self.studio_llm_model_by_kind.items():
                validate_model_keys(f"studio_llm_model_by_kind[{kind.value}]", [key], entries)
            force_tracing_off()
        except TracingEnabledError as exc:
            raise ValueError(str(exc)) from None
        return self

    @model_validator(mode="after")
    def validate_studio_chat(self) -> "Settings":
        """Fail loud on an unusable artist-chat configuration - before the first message.

        Checked only when ``STUDIO_CHAT_ENABLED`` is on, so a disabled feature never blocks boot.
        The chat model (and every per-product override) must be a registry key whose entry has
        ``supports_streaming``; the memory-draft model must be a registry key. A startup error
        naming the setting, never the first message's failure. Messages never carry a value.
        """
        if not self.studio_chat_enabled:
            return self
        entries = self.llm_model_entries()
        if not entries:
            raise ValueError("llm_models must not be empty when studio_chat_enabled is on")
        known_slugs = {product.value for product in PRODUCT_REGISTRY}
        try:
            validate_model_entries(entries, default_key=self.llm_default_model)
            validate_streaming_keys(
                "studio_chat_model", [self.studio_chat_model_key_default], entries
            )
            for slug, key in self.studio_chat_model_by_product.items():
                if slug not in known_slugs:
                    raise ValueError("studio_chat_model_by_product names an unknown product")
                validate_streaming_keys(f"studio_chat_model_by_product[{slug}]", [key], entries)
            validate_model_keys(
                "studio_memory_draft_model", [self.studio_memory_draft_model_key], entries
            )
        except LlmRegistryError as exc:
            raise ValueError(str(exc)) from None
        return self

    @model_validator(mode="after")
    def validate_suno_link(self) -> "Settings":
        """Fail loud on an incomplete Suno link - before the first user connects.

        Checked only when the link is served (``SUNO_LINK_ENABLED`` and ``STUDIO_ENABLED``), so a
        disabled feature never blocks boot. No network call is made here: discovery is lazy.
        Messages name the setting and never a value.
        """
        if not self.suno_link_active:
            return self
        missing = SUNO_LINK_REQUIRED_SCOPES - frozenset(self.suno_scopes.split())
        if missing:
            raise ValueError(
                f"suno_scopes must include {' '.join(sorted(missing))} when the Suno link is on"
            )
        if not self.suno_client_id.strip():
            raise ValueError("suno_client_id must be set when suno_link_enabled is on")
        if not self.suno_client_secret.get_secret_value().strip():
            raise ValueError("suno_client_secret must be set when suno_link_enabled is on")
        for name in (
            "suno_redirect_uri",
            "suno_auth_server_metadata_url",
            "suno_api_base_url",
            "suno_mcp_url",
        ):
            parsed = urlparse(getattr(self, name))
            if parsed.scheme != "https" or not parsed.netloc or parsed.fragment:
                raise ValueError(
                    f"{name} must be an absolute https URL when suno_link_enabled is on"
                )
        suffixes = parse_host_suffixes(self.suno_download_host_suffixes)
        if not suffixes:
            raise ValueError("suno_download_host_suffixes must be set when suno_link_enabled is on")
        if not all(is_host_suffix(suffix) for suffix in suffixes):
            raise ValueError(
                "suno_download_host_suffixes must list host names of at least two labels "
                "(no scheme, port, path or wildcard)"
            )
        self.external_token_key_ring()
        if self.redis_url is None:
            raise ValueError(
                "redis_url must be set when suno_link_enabled is on (the connect flow's "
                "single-use state)"
            )
        return self

    def external_token_key_ring(self) -> dict[str, bytes]:
        """``EXTERNAL_TOKEN_KEYS`` decoded, checked together with the active key id.

        Raises:
            ValueError: The ring is empty, a key id is empty or longer than 32 characters, a key
                is not base64 of exactly 32 bytes, or the active key id is not in the ring.
                Messages name the setting and never an id or a key.
        """
        if not self.external_token_keys:
            raise ValueError("external_token_keys must hold at least one key")
        ring: dict[str, bytes] = {}
        for key_id, encoded in self.external_token_keys.items():
            if not 1 <= len(key_id) <= _EXTERNAL_KEY_ID_MAX:
                raise ValueError("external_token_keys: every key id must be 1-32 characters")
            try:
                key = base64.b64decode(encoded.get_secret_value(), validate=True)
            except (binascii.Error, ValueError):
                key = b""
            if len(key) != _EXTERNAL_TOKEN_KEY_BYTES:
                raise ValueError(
                    "external_token_keys: every key must be base64 of exactly 32 bytes"
                )
            ring[key_id] = key
        if self.external_token_active_key not in ring:
            raise ValueError("external_token_active_key must name a key of external_token_keys")
        return ring

    @model_validator(mode="after")
    def validate_suno_generation(self) -> "Settings":
        """Fail loud on a generation configuration that could not work.

        Checked only when generation is served (``SUNO_GENERATION_ENABLED`` and the Suno link),
        so a disabled feature never blocks boot; the link's own settings were checked first.
        Messages name the setting and never a value.
        """
        if not self.suno_generation_active:
            return self
        if not host_matches_suffixes(
            _SUNO_GENERATED_DOWNLOAD_HOST,
            parse_host_suffixes(self.suno_download_host_suffixes),
        ):
            raise ValueError(
                "suno_download_host_suffixes must cover "
                f"{_SUNO_GENERATED_DOWNLOAD_HOST}, the host of a generated song's download, "
                "when suno_generation_enabled is on"
            )
        if SUNO_SPEND_SCOPE not in self.suno_generate_scopes.split():
            raise ValueError(
                f"suno_generate_scopes must include {SUNO_SPEND_SCOPE} when "
                "suno_generation_enabled is on"
            )
        return self

    @model_validator(mode="after")
    def validate_studio_final_cut_lease(self) -> "Settings":
        """The lease covers the assembly deadline and the uncancelled store budget."""
        if self.studio_final_cut_lease_seconds < (
            self.studio_final_cut_deadline_seconds + self.studio_final_cut_store_seconds
        ):
            raise ValueError(
                "studio_final_cut_lease_seconds must be at least "
                "studio_final_cut_deadline_seconds + studio_final_cut_store_seconds"
            )
        return self

    @model_validator(mode="after")
    def validate_audio_analysis_lease(self) -> "Settings":
        """The lease outlasts the deadline, or a sweep would requeue a job still running."""
        if self.audio_analysis_lease_seconds <= self.audio_analysis_deadline_seconds:
            raise ValueError(
                "audio_analysis_lease_seconds must be greater than audio_analysis_deadline_seconds"
            )
        return self

    @model_validator(mode="after")
    def validate_billing_pricing_tiers(self) -> "Settings":
        """Fail loud on a malformed top-up pricing config.

        An operator-configured pricing table must never be silently coerced —
        a typo here directly determines what customers are charged.
        """
        tiers = build_tiers(self.billing_pricing_tiers)

        if not tiers:
            raise ValueError("billing_pricing_tiers must not be empty")

        prev_discount = -1
        for tier in tiers:
            if tier.threshold_usd <= 0:
                raise ValueError(
                    f"billing_pricing_tiers thresholds must be positive (got {tier.threshold_usd})"
                )
            if not 0 <= tier.discount_pct <= 90:
                raise ValueError(
                    "billing_pricing_tiers discounts must be in [0, 90] "
                    f"(got {tier.discount_pct} at threshold {tier.threshold_usd})"
                )
            if tier.discount_pct < prev_discount:
                raise ValueError(
                    "billing_pricing_tiers discounts must be non-decreasing with ascending "
                    "thresholds (prevents split-payment arbitrage from a config typo)"
                )
            prev_discount = tier.discount_pct

        if self.billing_min_topup_usd >= self.billing_max_topup_usd:
            raise ValueError(
                "billing_min_topup_usd must be less than billing_max_topup_usd "
                f"(got min={self.billing_min_topup_usd}, max={self.billing_max_topup_usd})"
            )

        lowest_threshold = tiers[0].threshold_usd
        if lowest_threshold < self.billing_min_topup_usd:
            raise ValueError(
                "billing_min_topup_usd must be <= the lowest configured tier threshold "
                f"(got min={self.billing_min_topup_usd}, lowest threshold={lowest_threshold})"
            )

        return self

    # -------------------------------------------------------------------------
    # Computed fields
    # -------------------------------------------------------------------------

    @computed_field  # type: ignore[prop-decorator]
    @property
    def comfyui_base_url(self) -> str:
        """Construct ComfyUI base URL."""
        return f"http://{self.comfyui_host}:{self.comfyui_port}"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def r2_endpoint_url(self) -> str:
        """Construct R2 endpoint URL."""
        return f"https://{self.r2_account_id}.r2.cloudflarestorage.com"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def max_upload_size_bytes(self) -> int:
        """Maximum upload size in bytes."""
        return self.max_upload_size_mb * 1024 * 1024

    @property
    def audio_upload_max_bytes(self) -> int:
        """Maximum audio upload size in bytes."""
        return self.audio_upload_max_mb * 1024 * 1024

    @property
    def upload_request_max_body_bytes(self) -> int:
        """Request budget for the storage upload route, including multipart framing slack."""
        return (max(self.max_upload_size_mb, self.audio_upload_max_mb) + 1) * 1024 * 1024

    @property
    def media_ingest_provider_video_max_bytes(self) -> int:
        """Byte budget for provider-generated videos (download cap and ingest limit)."""
        return self.media_ingest_provider_video_max_mb * 1024 * 1024

    @property
    def studio_final_cut_max_bytes(self) -> int:
        """Byte budget of one final cut (size check, ingest limit and storage limit)."""
        return self.studio_final_cut_max_mb * 1024 * 1024

    @property
    def r2_configured(self) -> bool:
        """Check if R2 is properly configured."""
        return bool(self.r2_account_id and self.r2_access_key_id and self.r2_secret_access_key)

    @property
    def r2_public_assets_configured(self) -> bool:
        """Check if the dedicated public assets bucket (for currency logos) is configured."""
        return bool(self.r2_public_assets_bucket and self.r2_public_assets_url_base)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def grok_configured(self) -> bool:
        """Check if Grok API is configured."""
        return bool(self.xai_api_key)

    @property
    def studio_runs_active(self) -> bool:
        """Whether planner runs are served at all: the studio **and** the runs switch are on.

        Gates everything that spends: the model registry, the HTTP client and the run worker.
        """
        return self.studio_enabled and self.studio_runs_enabled

    @property
    def studio_chat_active(self) -> bool:
        """Whether the artist chat is served at all: the studio **and** the chat switch are on.

        Gates the chat routes, the chat task supervisor and the sweep worker.
        """
        return self.studio_enabled and self.studio_chat_enabled

    @property
    def audio_analysis_active(self) -> bool:
        """Whether the audio-analysis job routes and sweeps are served: the studio **and** the
        analysis switch are on."""
        return self.studio_enabled and self.audio_analysis_enabled

    @property
    def suno_link_active(self) -> bool:
        """Whether the Suno link is served: the studio **and** the link's switch are on.

        The routes also need the product's ``studio`` feature, which the studio guard checks.
        """
        return self.studio_enabled and self.suno_link_enabled

    @property
    def suno_generation_active(self) -> bool:
        """Whether Suno generation is served: its switch on top of the Suno link's."""
        return self.suno_generation_enabled and self.suno_link_active

    @property
    def studio_chat_model_key_default(self) -> str:
        """The registry key that answers chat messages unless a product overrides it."""
        return self.studio_chat_model or self.llm_default_model

    @property
    def studio_memory_draft_model_key(self) -> str:
        """The registry key that writes memory drafts."""
        return self.studio_memory_draft_model or self.llm_default_model

    def studio_chat_model_key(self, product_id: str) -> str:
        """The registry key that answers a chat message of ``product_id``: its override, else the
        chat model, else the default model. Pure; startup has already checked every value."""
        return self.studio_chat_model_by_product.get(product_id, self.studio_chat_model_key_default)

    @property
    def llm_required(self) -> bool:
        """Whether any enabled feature calls a chat model - the registry and HTTP client are needed.

        Gates everything that needs an API key: reading keys from the environment, building the
        registry and the shared HTTP client. Today the studio planner runs and the studio artist
        chat; a feature that joins (prompt extension, ...) adds its own switch here.
        """
        return self.studio_runs_active or self.studio_chat_active

    def llm_model_entries(self) -> dict[str, LlmModelEntry]:
        """The decoded ``LLM_MODELS`` registry entries.

        Raises:
            LlmRegistryError: An entry does not decode.
        """
        return parse_model_entries(self.llm_models)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def model_studio_configured(self) -> bool:
        """Check if Alibaba Model Studio (Wan) is configured."""
        return bool(self.model_studio_base_url and self.model_studio_api_key)

    @property
    def github_auth_mode(self) -> GitHubAuthMode:
        """Which credential reaches the private aisha / ai-bundles repos."""
        if self.github_app_id is not None:
            return GitHubAuthMode.app
        return GitHubAuthMode.pat if self.github_content_token else GitHubAuthMode.none

    @property
    def github_app_private_key_pem(self) -> bytes | None:
        """Decoded App private key (validated at boot); ``None`` outside App mode."""
        if self.github_app_private_key_b64 is None:
            return None
        return _decode_github_app_private_key(self.github_app_private_key_b64.get_secret_value())

    @property
    def github_repositories(self) -> tuple[str, str]:
        """Bare repo names (``aisha``, ``ai-bundles``) an installation token is scoped to.

        Derived from the repo URLs so the scope can never drift from what apex and
        the nodes actually clone. Only meaningful in App mode, where the validator
        guarantees both URLs parse.

        Raises:
            ValueError: a repo URL is not ``https://github.com/{owner}/{repo}[.git]``.
        """
        aisha = parse_github_repo_url(self.aisha_repo_url)
        bundles = parse_github_repo_url(self.ai_bundles_repo_url)
        if aisha is None or bundles is None:
            raise ValueError("aisha_repo_url and ai_bundles_repo_url must be github.com repo URLs")
        return aisha[1], bundles[1]

    @property
    def vastai_configured(self) -> bool:
        """Check if Vast.ai API is configured."""
        return bool(self.vastai_api_key)

    @property
    def aisha_cf_configured(self) -> bool:
        """Check if Cloudflare API is configured for per-session GPU node tunnels."""
        return bool(self.aisha_cf_api_token and self.aisha_cf_account_id and self.aisha_cf_zone_id)

    @property
    def push_enabled(self) -> bool:
        """Check if Web Push is configured: all three VAPID fields plus Redis."""
        return bool(
            self.vapid_public_key
            and self.vapid_private_key
            and self.vapid_subject
            and self.redis_url
        )

    @property
    def telegram_enabled(self) -> bool:
        """Telegram ops notifications require the bot token AND Redis."""
        return bool(self.telegram_bot_token and self.redis_url)

    @property
    def grok_billing(self) -> GrokBillingConfig:
        """Get Grok billing configuration."""
        return GrokBillingConfig(
            moderation_billing_policy=self.grok_moderation_billing_policy,
        )

    @property
    def stripe_configured(self) -> bool:
        """Check if Stripe is configured for at least one product."""
        per_product = bool(
            (self.stripe_secret_key_vex and self.stripe_webhook_secret_vex)
            or (self.stripe_secret_key_synthara and self.stripe_webhook_secret_synthara)
        )
        legacy = bool(self.stripe_secret_key and self.stripe_webhook_secret)
        return per_product or legacy

    @property
    def nowpayments_configured(self) -> bool:
        """Check if NowPayments is configured for at least one product."""
        per_product = bool(self.nowpayments_api_key_vex and self.nowpayments_ipn_secret_vex)
        legacy = bool(self.nowpayments_api_key and self.nowpayments_ipn_secret)
        return per_product or legacy

    def stripe_secret_key_for(self, product_id: str) -> str:
        """Resolve the Stripe secret key for a product, falling back to the legacy key.

        Explicit per-product dict (not getattr reflection) so an unrecognized
        product_id can never probe an unrelated attribute name.

        Raises:
            RuntimeError: Neither a per-product nor a legacy key is configured.
        """
        per_product = {
            "vex": self.stripe_secret_key_vex,
            "synthara": self.stripe_secret_key_synthara,
        }.get(product_id)
        if key := per_product or self.stripe_secret_key:
            return key
        raise RuntimeError(f"No Stripe secret key configured for product '{product_id}'")

    def stripe_webhook_secret_for(self, product_id: str) -> str:
        """Resolve the Stripe webhook signing secret for a product.

        Raises:
            RuntimeError: Neither a per-product nor a legacy secret is configured.
        """
        per_product = {
            "vex": self.stripe_webhook_secret_vex,
            "synthara": self.stripe_webhook_secret_synthara,
        }.get(product_id)
        if secret := per_product or self.stripe_webhook_secret:
            return secret
        raise RuntimeError(f"No Stripe webhook secret configured for product '{product_id}'")

    def nowpayments_api_key_for(self, product_id: str) -> str:
        """Resolve the NowPayments API key for a product.

        Raises:
            RuntimeError: Neither a per-product nor a legacy key is configured.
        """
        per_product = {"vex": self.nowpayments_api_key_vex}.get(product_id)
        if key := per_product or self.nowpayments_api_key:
            return key
        raise RuntimeError(f"No NowPayments API key configured for product '{product_id}'")

    def _nowpayments_ipn_secret_with_source(
        self, product_id: str
    ) -> tuple[str, Literal["per_product", "legacy_global"]]:
        if per_product := {"vex": self.nowpayments_ipn_secret_vex}.get(product_id):
            return per_product, "per_product"
        if self.nowpayments_ipn_secret:
            return self.nowpayments_ipn_secret, "legacy_global"
        raise RuntimeError(f"No NowPayments IPN secret configured for product '{product_id}'")

    def nowpayments_ipn_secret_for(self, product_id: str) -> str:
        """Resolve the NowPayments IPN HMAC secret for a product.

        Raises:
            RuntimeError: Neither a per-product nor a legacy secret is configured.
        """
        secret, _source = self._nowpayments_ipn_secret_with_source(product_id)
        return secret

    def nowpayments_ipn_secret_source_for(
        self, product_id: str
    ) -> Literal["per_product", "legacy_global"]:
        """Which credential source resolved the IPN secret — diagnostic only, never the value.

        Raises:
            RuntimeError: Neither a per-product nor a legacy secret is configured.
        """
        _secret, source = self._nowpayments_ipn_secret_with_source(product_id)
        return source

    @property
    def served_product_configs(self) -> tuple[ProductConfig, ...]:
        """Configs of the served products, in registry order."""
        return tuple(c for p, c in PRODUCT_REGISTRY.items() if p in self.served_products)

    def app_url_for(self, product_slug: str) -> str:
        """Frontend base URL for a product (``app_url_{slug}``).

        Explicit per-product dict (not getattr reflection) so an unrecognized
        slug can never probe an unrelated attribute name.

        Raises:
            KeyError: Unknown product slug.
        """
        return {
            "vex": self.app_url_vex,
            "synthara": self.app_url_synthara,
        }[product_slug]

    def api_public_url_for(self, product_slug: str) -> str | None:
        """Public origin of this API for a product (``api_public_url_{slug}``), if set.

        Raises:
            KeyError: Unknown product slug.
        """
        return {
            "vex": self.api_public_url_vex,
            "synthara": self.api_public_url_synthara,
        }[product_slug]

    @property
    def email_configured(self) -> bool:
        """Return True when a real email provider is configured."""
        return bool(self.resend_api_key)

    def _field_upper_bound(self, field_name: str) -> int:
        """Extract a Settings field's `Field(le=...)` constraint (F3, issue #142).

        Raises:
            ValueError: The named field has no `Le` constraint — a
                programming error, not a runtime condition.
        """
        for constraint in type(self).model_fields[field_name].metadata:
            if isinstance(constraint, Le) and isinstance(constraint.le, int):
                return constraint.le
        raise ValueError(
            f"Settings field {field_name!r} has no integer upper-bound (le) constraint"
        )

    @property
    def max_revocation_epoch_ttl_seconds(self) -> int:
        """Upper-bound TTL for TokenRevocationService's bulk-revocation epoch keys.

        Derived from the *maximum permitted* values of
        jwt_access_token_expire_minutes (Field(le=60)) and
        content_cookie_ttl_hours (Field(le=168)) — not their currently
        configured values (issue #142 F3). A deployment that lowers either
        setting later must not strand epoch keys with a TTL shorter than
        tokens minted under the old, higher setting: those tokens would
        remain cryptographically valid after their epoch key silently
        expired, un-revoking them. Read dynamically from the Field
        constraints (rather than duplicated constants) so the two can never
        drift apart — the exact class of bug this fixes.
        """
        return max(
            self._field_upper_bound("jwt_access_token_expire_minutes") * 60,
            self._field_upper_bound("content_cookie_ttl_hours") * 3600,
        )


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()


def reset_settings() -> None:
    """Reset cached settings (useful for testing)."""
    get_settings.cache_clear()
