"""Shared enum and literal values used across API, persistence, and worker code."""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, Final, Literal, assert_never

if TYPE_CHECKING:
    from collections.abc import Mapping


SearchKind = Literal["artist", "project", "track", "memory", "lyrics"]
"""A supported Studio catalog search kind, shared by its service and repository."""

ReleaseKindArg = Literal["single", "ep", "album"]
"""A release kind accepted by the Studio catalog tools."""

TrackInclude = Literal["plan", "lyrics", "audio", "suno", "analysis", "releases", "release_kit"]
"""A section of a Studio track exposed by the catalog tools."""


class StudioReleaseDestination(StrEnum):
    """Where a Studio track was released."""

    SOUNDCLOUD = "soundcloud"
    BANDCAMP = "bandcamp"
    YOUTUBE = "youtube"
    TIKTOK = "tiktok"
    SUNO = "suno"
    SPOTIFY = "spotify"
    APPLE_MUSIC = "apple_music"
    OTHER = "other"
    OFFLINE = "offline"


class StudioArtworkSource(StrEnum):
    """Where a track's resolved artwork comes from."""

    TRACK = "track"
    PROJECT = "project"


class ArtworkIneligibleReason(StrEnum):
    """Why a held image does not meet Studio artwork requirements."""

    FORMAT_NOT_ACCEPTED = "format_not_accepted"
    DIMENSIONS_UNKNOWN = "dimensions_unknown"
    NOT_SQUARE = "not_square"
    TOO_SMALL = "too_small"


class Product(StrEnum):
    """Product identifiers."""

    VEX = "vex"
    SYNTHARA = "synthara"


class MediaHashSourceKind(StrEnum):
    """Owner of a stored media hash."""

    UPLOAD = "upload"
    OUTPUT = "output"


class MediaHashMediaType(StrEnum):
    """Kind of original media represented by a hash."""

    IMAGE = "image"
    VIDEO = "video"


class WorkerMode(StrEnum):
    """Which in-process background workers a Granian process should run.

    ``workers_only`` (a dedicated worker process, no API routes) is
    deliberately not modeled yet — it needs its own ``src.workers.runner``
    entrypoint, which is a separate arc.
    """

    all = "all"
    api_only = "api_only"


class GitHubAuthMode(StrEnum):
    """How apex (and, via the node token endpoint, GPU nodes) authenticate to GitHub.

    Derived from ``Settings``: ``app`` when the ``GITHUB_APP_*`` trio is set,
    ``pat`` when only ``AI_BUNDLES_GITHUB_TOKEN`` is, ``none`` when neither is
    (a misconfiguration for any GPU-session flow — the repos are private).
    """

    app = "app"
    pat = "pat"
    none = "none"


class Provider(StrEnum):
    """Generation provider."""

    AISHA = "aisha"
    GROK = "grok"
    ALIBABA = "alibaba"

    @property
    def provisioning_mode(self) -> ProvisioningMode:
        """Provisioning mode for this provider. Raises if undeclared."""
        try:
            return _PROVISIONING_MODE_BY_PROVIDER[self]
        except KeyError as exc:  # pragma: no cover - guarded by completeness test
            raise RuntimeError(
                f"No provisioning mode declared for provider {self.value!r}; "
                f"add an entry to _PROVISIONING_MODE_BY_PROVIDER"
            ) from exc


class ProvisioningMode(StrEnum):
    """How a provider's compute is made available."""

    ALWAYS_ON = "always_on"  # cloud API; usable whenever the provider is configured
    ON_DEMAND = "on_demand"  # requires a per-user GPU session before generation


_PROVISIONING_MODE_BY_PROVIDER: dict[Provider, ProvisioningMode] = {
    Provider.AISHA: ProvisioningMode.ON_DEMAND,
    Provider.GROK: ProvisioningMode.ALWAYS_ON,
    Provider.ALIBABA: ProvisioningMode.ALWAYS_ON,
}


class ModelType(StrEnum):
    """Available model types."""

    AISHA_IMAGE = "aisha-image"
    AISHA_IMAGE_LITE = "aisha-image-lite"
    AISHA_VIDEO = "aisha-video"

    # Grok models
    GROK_IMAGINE_IMAGE = "grok-imagine-image"  # T2I, I2I (editing)
    GROK_2_IMAGE = "grok-2-image-1212"  # T2I only (older, different pricing)
    GROK_IMAGINE_VIDEO = "grok-imagine-video"  # T2V, I2V, V2V, FLF2V

    # Alibaba Model Studio models
    WAN_3_VIDEO = "wan3.0-video"  # T2V, I2V, FLF2V, V2V, R2V

    @property
    def provider(self) -> Provider:
        """Get the provider for this model type."""
        from src.core.model_registry import get_model_meta

        return get_model_meta(self).provider

    @property
    def output_media(self) -> frozenset[MediaKind]:
        """Media kinds this model can emit, derived from registry sections."""
        from src.core.model_registry import get_model_meta

        meta = get_model_meta(self)
        return frozenset(
            kind
            for kind, section_name in _META_BY_MEDIA.items()
            if getattr(meta, section_name) is not None
        )

    def supports_generation_type(self, gen_type: GenerationType) -> bool:
        """Check if this model supports the given generation type.

        Derives compatibility from registry metadata rather than
        hardcoded member lists.
        """
        from src.core.model_registry import get_model_meta

        return gen_type in get_model_meta(self).generation_modes

    @property
    def max_concurrent_outputs(self) -> int:
        """Maximum number of outputs this model can produce per request."""
        from src.core.model_registry import get_model_meta

        return get_model_meta(self).max_concurrent_outputs

    @property
    def requires_age_verification(self) -> bool:
        """Check if this model requires age verification before generation."""
        from src.core.model_registry import get_model_meta

        return get_model_meta(self).requires_age_verification


class GenerationType(StrEnum):
    """Generation type: what a request takes as input and emits as output."""

    T2I = "t2i"
    I2I = "i2i"
    T2V = "t2v"
    I2V = "i2v"
    V2V = "v2v"  # Video-to-video (editing)
    FLF2V = "flf2v"  # First-last-frame to video
    R2V = "r2v"  # Reference images to video

    @property
    def input_kinds(self) -> frozenset[MediaKind]:
        """Owned library-media kinds this generation type accepts as input."""
        return _GENERATION_TYPE_MEDIA[self][0]

    @property
    def output_kind(self) -> MediaKind:
        """Media kind emitted by this generation type."""
        return _GENERATION_TYPE_MEDIA[self][1]


class VideoPollStatus(StrEnum):
    """Observed outcome of one provider video-job poll.

    Distinct from JobStatus: this describes what the provider reported for a
    single poll, not the GenerationJob's persisted status. The caller (worker
    or read-through poller) is responsible for driving the actual JobStatus
    transition based on this outcome.
    """

    STILL_RUNNING = "still_running"
    COMPLETED = "completed"
    FAILED = "failed"


class JobStatus(StrEnum):
    """Job execution status."""

    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    MODERATED = "moderated"

    @classmethod
    def in_flight(cls) -> tuple[JobStatus, ...]:
        """Statuses whose upstream work is accepted but not yet settled.

        A job in one of these cannot be soft-deleted (Z1): enforced by the
        ``ck_generation_jobs_not_deleted_in_flight`` CHECK constraint.
        """
        return (cls.PENDING, cls.QUEUED, cls.RUNNING)


class SoftDeleteOutcome(StrEnum):
    """Result of ``JobRepository.soft_delete``."""

    DELETED = "deleted"
    NOT_FOUND = "not_found"
    IN_FLIGHT = "in_flight"
    """The job is still running (already charged, cannot be stopped); delete it once it finishes."""
    HELD = "held"
    """One of the job's outputs is held (pinned) by another context; release it first."""


class AssetDeleteOutcome(StrEnum):
    """Result of ``LibraryService.delete_asset``."""

    DELETED = "deleted"
    NOT_FOUND = "not_found"
    HELD = "held"
    """The asset is held (pinned) by another context: nothing was changed."""


class AspectRatio(StrEnum):
    """Supported aspect ratios."""

    RATIO_2_3 = "2:3"
    RATIO_3_2 = "3:2"
    RATIO_1_1 = "1:1"
    RATIO_9_16 = "9:16"
    RATIO_16_9 = "16:9"
    RATIO_3_4 = "3:4"
    RATIO_4_3 = "4:3"

    def as_fraction(self) -> tuple[int, int]:
        """Return (w, h) integer ratio components, e.g. RATIO_3_4 -> (3, 4)."""
        w_str, h_str = self.value.split(":")
        return int(w_str), int(h_str)


class VideoResolution(StrEnum):
    """Supported video resolutions; each model narrows via ``VideoMeta.resolutions``."""

    RES_480P = "480p"
    RES_720P = "720p"
    RES_1080P = "1080p"


class VideoParameter(StrEnum):
    """Optional video request parameters a model may declare support for."""

    AUDIO = "audio"
    PROMPT_EXTEND = "prompt_extend"


class Resolution(StrEnum):
    """Image quality tier (maps to a target megapixel budget; see core.resolution)."""

    DRAFT = "draft"
    STANDARD = "standard"
    HIGH = "high"
    ULTRA = "ultra"


class Sampler(StrEnum):
    """ComfyUI sampler names (common subset)."""

    EULER = "euler"
    EULER_ANCESTRAL = "euler_ancestral"
    EULER_CFG_PP = "euler_cfg_pp"
    HEUN = "heun"
    DPM_2 = "dpm_2"
    DPM_2_ANCESTRAL = "dpm_2_ancestral"
    LMS = "lms"
    DPMPP_2S_ANCESTRAL = "dpmpp_2s_ancestral"
    DPMPP_SDE = "dpmpp_sde"
    DPMPP_2M = "dpmpp_2m"
    DPMPP_2M_SDE = "dpmpp_2m_sde"
    DPMPP_3M_SDE = "dpmpp_3m_sde"
    DDIM = "ddim"
    UNI_PC = "uni_pc"
    UNI_PC_BH2 = "uni_pc_bh2"
    LCM = "lcm"
    RES_MULTISTEP = "res_multistep"


class Scheduler(StrEnum):
    """ComfyUI scheduler names (common subset)."""

    NORMAL = "normal"
    KARRAS = "karras"
    EXPONENTIAL = "exponential"
    SGM_UNIFORM = "sgm_uniform"
    SIMPLE = "simple"
    DDIM_UNIFORM = "ddim_uniform"
    BETA = "beta"
    LINEAR_QUADRATIC = "linear_quadratic"
    KL_OPTIMAL = "kl_optimal"


class MediaFormat(StrEnum):
    """Supported media formats."""

    # Image formats
    PNG = "png"
    JPEG = "jpeg"
    WEBP = "webp"
    # Video formats
    MP4 = "mp4"
    WEBM = "webm"
    MOV = "mov"
    # Audio formats (S2a): stored as the upload's own container, remuxed without re-encoding.
    MP3 = "mp3"
    M4A = "m4a"
    WAV = "wav"
    FLAC = "flac"

    @classmethod
    def from_content_type(cls, content_type: str) -> MediaFormat:
        """Get format from MIME type.

        Accepts the stored audio types and the aliases clients send for them
        (``audio/mp3``, ``audio/x-m4a``, ``audio/aac``, ``audio/x-wav``,
        ``audio/wave``, ``audio/x-flac``).
        """
        mapping = {
            "image/png": cls.PNG,
            "image/jpeg": cls.JPEG,
            "image/jpg": cls.JPEG,
            "image/webp": cls.WEBP,
            "video/mp4": cls.MP4,
            "video/webm": cls.WEBM,
            "video/quicktime": cls.MOV,
            "audio/mpeg": cls.MP3,
            "audio/mp3": cls.MP3,
            "audio/mp4": cls.M4A,
            "audio/x-m4a": cls.M4A,
            "audio/aac": cls.M4A,
            "audio/wav": cls.WAV,
            "audio/x-wav": cls.WAV,
            "audio/wave": cls.WAV,
            "audio/flac": cls.FLAC,
            "audio/x-flac": cls.FLAC,
        }
        fmt = mapping.get(content_type.lower())
        if fmt is None:
            raise ValueError(f"Unsupported content type: {content_type}")
        return fmt

    @classmethod
    def from_extension(cls, ext: str) -> MediaFormat:
        """Get format from file extension."""
        ext = ext.lower().lstrip(".")
        mapping = {
            "png": cls.PNG,
            "jpeg": cls.JPEG,
            "jpg": cls.JPEG,
            "webp": cls.WEBP,
            "mp4": cls.MP4,
            "webm": cls.WEBM,
            "mov": cls.MOV,
            "mp3": cls.MP3,
            "m4a": cls.M4A,
            "wav": cls.WAV,
            "flac": cls.FLAC,
        }
        fmt = mapping.get(ext)
        if fmt is None:
            raise ValueError(f"Unsupported extension: {ext}")
        return fmt

    @property
    def content_type(self) -> str:
        """Get MIME type for format."""
        return {
            self.PNG: "image/png",
            self.JPEG: "image/jpeg",
            self.WEBP: "image/webp",
            self.MP4: "video/mp4",
            self.WEBM: "video/webm",
            self.MOV: "video/quicktime",
            self.MP3: "audio/mpeg",
            self.M4A: "audio/mp4",
            self.WAV: "audio/wav",
            self.FLAC: "audio/flac",
        }[self]

    @property
    def extension(self) -> str:
        """Get file extension for format."""
        return self.value

    @property
    def kind(self) -> MediaKind:
        """The library media kind this format belongs to (exhaustive: mypy finds a new format)."""
        match self:
            case MediaFormat.PNG | MediaFormat.JPEG | MediaFormat.WEBP:
                return MediaKind.IMAGE
            case MediaFormat.MP4 | MediaFormat.WEBM | MediaFormat.MOV:
                return MediaKind.VIDEO
            case MediaFormat.MP3 | MediaFormat.M4A | MediaFormat.WAV | MediaFormat.FLAC:
                return MediaKind.AUDIO
            case _:
                assert_never(self)

    @property
    def is_video(self) -> bool:
        """Check if this is a video format."""
        return self.kind is MediaKind.VIDEO

    @property
    def is_image(self) -> bool:
        """Check if this is an image format (an audio format is not one)."""
        return self.kind is MediaKind.IMAGE

    @property
    def is_audio(self) -> bool:
        """Check if this is an audio format."""
        return self.kind is MediaKind.AUDIO


class MediaKind(StrEnum):
    """Supported owned-library media kinds."""

    IMAGE = "image"
    VIDEO = "video"
    AUDIO = "audio"


class MediaSlot(StrEnum):
    """Named media positions supplied by a generation request."""

    REFERENCE = "reference"
    FIRST_FRAME = "first_frame"
    LAST_FRAME = "last_frame"
    SOURCE = "source"


MEDIA_SLOT_KINDS: Final[Mapping[MediaSlot, MediaKind]] = {
    MediaSlot.REFERENCE: MediaKind.IMAGE,
    MediaSlot.FIRST_FRAME: MediaKind.IMAGE,
    MediaSlot.LAST_FRAME: MediaKind.IMAGE,
    MediaSlot.SOURCE: MediaKind.VIDEO,
}


_GENERATION_TYPE_MEDIA: Final[Mapping[GenerationType, tuple[frozenset[MediaKind], MediaKind]]] = {
    GenerationType.T2I: (frozenset(), MediaKind.IMAGE),
    GenerationType.I2I: (frozenset({MediaKind.IMAGE}), MediaKind.IMAGE),
    GenerationType.T2V: (frozenset(), MediaKind.VIDEO),
    GenerationType.I2V: (frozenset({MediaKind.IMAGE}), MediaKind.VIDEO),
    GenerationType.FLF2V: (frozenset({MediaKind.IMAGE}), MediaKind.VIDEO),
    GenerationType.V2V: (frozenset({MediaKind.VIDEO}), MediaKind.VIDEO),
    GenerationType.R2V: (frozenset({MediaKind.IMAGE}), MediaKind.VIDEO),
}

_META_BY_MEDIA: Final[Mapping[MediaKind, str]] = {
    MediaKind.IMAGE: "image",
    MediaKind.VIDEO: "video",
    MediaKind.AUDIO: "audio",
}


# Kept as a compatibility alias while library consumers migrate to the
# generic media vocabulary.  This is intentionally an alias, not a second
# enum: serialized values and identity comparisons stay identical.
OutputMediaType = MediaKind


class UnknownMediaTypeError(ValueError):
    """Raised when a MIME type cannot be represented by ``MediaKind``."""


_MEDIA_KIND_PREFIXES: Final[tuple[tuple[str, MediaKind], ...]] = (
    ("image/", MediaKind.IMAGE),
    ("video/", MediaKind.VIDEO),
    ("audio/", MediaKind.AUDIO),
)


def media_kind_from_content_type(content_type: str) -> MediaKind:
    """Return the library media kind represented by ``content_type``.

    Image, video and audio MIME families are library media.  Treating an
    unknown family as an image would incorrectly make it selectable by
    image-only generation models, so it is an explicit error instead.  Callers
    handle ``MediaKind.AUDIO`` deliberately: audio is a library kind but never
    a generation input, and it has no thumbnail.
    """
    for prefix, kind in _MEDIA_KIND_PREFIXES:
        if content_type.startswith(prefix):
            return kind
    raise UnknownMediaTypeError(f"Unsupported media content type: {content_type}")


class LibrarySort(StrEnum):
    """Sort order for the library list endpoint."""

    NEWEST = "newest"
    OLDEST = "oldest"
    EXPIRING_SOON = "expiring_soon"
    """Ascending by effective expiry — soonest-to-expire first, held assets last (P6)."""


class LibraryGroupSourceType(StrEnum):
    """Type of input source for library group-detail lineage display."""

    UPLOAD = "upload"
    OUTPUT = "output"


class LibraryBadge(StrEnum):
    """Badge type for a library group detail — describes the input source."""

    IMAGE = "image"
    PROMPT = "prompt"


class LegalDocumentType(StrEnum):
    """Versioned legal document kinds.

    Values are also the directory names under ``legal/{product}/``.
    """

    TERMS = "terms"
    PRIVACY = "privacy"
    SENSITIVE_DATA_CONSENT = "sensitive_data_consent"


class LegalAction(StrEnum):
    """Kind of event recorded in ``legal_acceptances``."""

    ACCEPT = "accept"  # for PRIVACY this records acknowledgement, not consent
    WITHDRAW = "withdraw"


class LegalAcceptanceSource(StrEnum):
    """Where a legal acceptance/withdrawal event originated."""

    SIGNUP = "signup"
    REACCEPT = "reaccept"
    ACCOUNT_CLOSURE = "account_closure"


class FeedbackCategory(StrEnum):
    """What an in-product problem report is about (chosen by the user)."""

    BUG = "bug"
    GENERATION = "generation"
    BILLING = "billing"
    ACCOUNT = "account"
    CONTENT = "content"
    OTHER = "other"


class FeedbackStatus(StrEnum):
    """Triage lifecycle of a problem report: ``open → in_progress → resolved | dismissed``.

    Terminal states are terminal-once (no reopen). Self-transitions are not
    allowed — a PATCH to the current status is a conflict, not a no-op.
    """

    OPEN = "open"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"

    @property
    def is_terminal(self) -> bool:
        """Whether no further status transition is possible (no outgoing transitions)."""
        return not _FEEDBACK_TRANSITIONS[self]

    def can_transition_to(self, target: FeedbackStatus) -> bool:
        """Whether an admin may move a report from this status to ``target``."""
        return target in _FEEDBACK_TRANSITIONS[self]


_FEEDBACK_TRANSITIONS: Final[Mapping[FeedbackStatus, frozenset[FeedbackStatus]]] = {
    FeedbackStatus.OPEN: frozenset(
        {FeedbackStatus.IN_PROGRESS, FeedbackStatus.RESOLVED, FeedbackStatus.DISMISSED}
    ),
    FeedbackStatus.IN_PROGRESS: frozenset({FeedbackStatus.RESOLVED, FeedbackStatus.DISMISSED}),
    FeedbackStatus.RESOLVED: frozenset(),
    FeedbackStatus.DISMISSED: frozenset(),
}


class SubscriptionTier(StrEnum):
    """User subscription tiers."""

    FREE = "free"
    BASIC = "basic"
    PRO = "pro"
    ENTERPRISE = "enterprise"


class AccountType(StrEnum):
    """Token account types."""

    PERSONAL = "personal"
    ENTERPRISE = "enterprise"


class TransactionType(StrEnum):
    """Token transaction types."""

    CREDIT = "credit"
    DEBIT = "debit"
    REFUND = "refund"
    ADMIN_ADJUSTMENT = "admin_adjustment"
    SIGNUP_BONUS = "signup_bonus"


class SignupBonusStatus(StrEnum):
    """State of a bonus a user earned by verifying an email address."""

    GRANTED = "granted"
    HELD = "held"
    """Earned over the product's daily limit; waits for an admin to release it."""


class PaymentStatus(StrEnum):
    """Payment processing status.

    PARTIALLY_PAID is informative and non-terminal: it never blocks IPN
    reprocessing. Only COMPLETED does — a later ``finished`` IPN after a
    partial credit must still be processed to collect the remainder.
    """

    PENDING = "pending"
    PARTIALLY_PAID = "partially_paid"
    COMPLETED = "completed"
    FAILED = "failed"
    REFUNDED = "refunded"


class OrgRole(StrEnum):
    """Organization member roles."""

    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"


class UserRole(StrEnum):
    """User account roles.

    SYSTEM     — internal sentinel user (seeded by migration, cannot authenticate).
    SUPERADMIN — full administrative access including role management.
    ADMIN      — administrative access to the platform (no role escalation).
    USER       — standard authenticated user (default for all registrations).
    """

    SYSTEM = "system"
    SUPERADMIN = "superadmin"
    ADMIN = "admin"
    USER = "user"


class AdminPermission(StrEnum):
    """Granular permissions grantable to admin-role users by superadmins.

    BILLING_ADJUST — allows use of POST /v1/admin/accounts/{id}/adjust.
    """

    BILLING_ADJUST = "billing_adjust"


class RefreshTokenRevocationReason(StrEnum):
    """Why a refresh token was revoked (issue #142 B2).

    Read by ``AuthService.refresh_tokens`` to distinguish a benign lost race
    against a bulk revocation (``BULK_REVOCATION`` — e.g. logging out on one
    device while another device concurrently refreshes) from every other
    cause, which still raises ``TokenReuseDetectedError``. Legacy rows
    revoked before this column existed have ``revoked_reason IS NULL``,
    which is deliberately *not* ``BULK_REVOCATION`` and therefore still
    triggers the theft path — no backfill needed, no weakening of existing
    detection.
    """

    ROTATED = "rotated"
    BULK_REVOCATION = "bulk_revocation"
    SINGLE_LOGOUT = "single_logout"
    REUSE_DETECTED = "reuse_detected"


class NotificationLevel(StrEnum):
    """Severity level for system notifications and credit warnings."""

    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class ComponentStatus(StrEnum):
    """Health status of a single component."""

    healthy = "healthy"
    degraded = "degraded"
    unhealthy = "unhealthy"
    unknown = "unknown"
    inactive = "inactive"


class ComponentCategory(StrEnum):
    """Taxonomy bucket for a health component."""

    infrastructure = "infrastructure"
    cloud_provider = "cloud_provider"
    platform_api = "platform_api"
    gpu_session = "gpu_session"
    workers = "workers"


class GpuSessionStatus(StrEnum):
    """GPU session lifecycle states."""

    pending = "pending"  # session requested, node not yet provisioned
    provisioning = "provisioning"  # Vast.ai node is starting up
    active = "active"  # node is up, ComfyUI is reachable
    stale = "stale"  # node was active but is now unreachable
    paused = "paused"  # user paused — Vast.ai instance stopped, disk retained
    resuming = "resuming"  # user resumed — Vast.ai instance restarting
    stopping = "stopping"  # user requested stop, teardown in progress
    stopped = "stopped"  # session ended normally
    failed = "failed"  # provisioning or runtime failure


# These values mirror gearbox/aisha
# src/ai_content_service/telemetry_contract.py at a7a65d864231c31709124dfe3c6c74a99ea5a0a9.
# Change these operation, phase, work-unit, and ETA-basis vocabularies only in
# lockstep with that contract.
class OperationKind(StrEnum):
    """The provisioning-like activity represented by an operation stream."""

    session_bootstrap = "session_bootstrap"
    bundle_provision = "bundle_provision"
    bundle_removal = "bundle_removal"
    comfyui_restart = "comfyui_restart"


class OperationStatus(StrEnum):
    """Lifecycle state for an operation."""

    queued = "queued"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"


class ProvisioningPhase(StrEnum):
    """Stable identifiers for individual provisioning phases."""

    preflight = "preflight"
    comfyui = "comfyui"
    requirements_base = "requirements_base"
    requirements_locked = "requirements_locked"
    custom_nodes = "custom_nodes"
    models = "models"
    workflow = "workflow"
    verifying = "verifying"
    restart = "restart"


class WorkUnit(StrEnum):
    """Units used by Aisha operation telemetry work counters."""

    bytes = "bytes"
    files = "files"
    items = "items"


class RateUnit(StrEnum):
    """Units used by Aisha operation telemetry rates."""

    bytes_per_second = "bytes_per_second"


class EtaBasis(StrEnum):
    """Permitted ETA derivations. Mirrors Aisha's telemetry_contract.EtaBasis."""

    live_throughput = "live_throughput"


TERMINAL_OPERATION_STATUSES: frozenset[OperationStatus] = frozenset(
    {OperationStatus.succeeded, OperationStatus.failed}
)


# True lifecycle end. A session in one of these states no longer exists for
# routing purposes and FREES the (user, product, model_type) slot, so a new
# session may be started. `stopping` is deliberately EXCLUDED — teardown is in
# progress and the slot is still occupied.
TERMINAL_GPU_SESSION_STATUSES: frozenset[GpuSessionStatus] = frozenset(
    {GpuSessionStatus.stopped, GpuSessionStatus.failed}
)

# Teardown-in-progress OR ended. Used where `stop()` must be idempotent and where
# provisioning transitions must abort. Does NOT free the slot. This is the strict
# superset that ADDS `stopping`.
STOPPING_OR_TERMINAL_GPU_SESSION_STATUSES: frozenset[GpuSessionStatus] = (
    TERMINAL_GPU_SESSION_STATUSES | {GpuSessionStatus.stopping}
)


class ProbeOutcome(StrEnum):
    """Result of GpuProvisioningWorker._probe_comfyui — replaces a bare bool.

    A bare bool collapsed "not ready yet" and "ready, but the bundle contract can
    never be satisfied" into the same value, which is why a node whose declared
    checkpoint (or readiness marker) never appears could sit in 'provisioning' for
    the full timeout window (2026-09-13 staging incident) instead of failing fast.
    """

    ready = "ready"
    not_ready = "not_ready"  # unreachable, non-200, or a transient/apex-side probe issue
    contract_failed = "contract_failed"  # 200 + declared checkpoint or marker absent


class ScriptVariant(StrEnum):
    """Bootstrap-script flavors served by GET /v1/provisioning/scripts/{variant}/{ref}.

    Each member maps to a hard-coded (repo, path) pair in
    src/core/constants.py.SCRIPT_VARIANT_SOURCES — repo/path are never taken
    from the request (D3). ``base`` is a reserved slot with no mapping yet.
    """

    comfyui = "comfyui"
    base = "base"


class ScriptServeOutcome(StrEnum):
    """HTTP-mapping outcome of one provisioning-script request."""

    ok = "ok"
    bad_request = "bad_request"
    unauthorized = "unauthorized"
    not_found = "not_found"
    unavailable = "unavailable"


class DeploymentStatus(StrEnum):
    """Lifecycle states for one gpu_session_deployments row.

    ``pending_restart`` (P4 forward slot) is a boolean column, not a status —
    a deployment can be 'active' from a previous restart while a newer
    sibling awaits one, so it is orthogonal to this vocabulary.
    """

    deploying = "deploying"  # provisioning in progress; not yet routable
    active = "active"  # routable — generation may target this deployment
    removing = "removing"  # forward slot for P4's remove endpoint; no writer in P2
    removed = "removed"  # torn down; frees the uniqueness slot
    failed = "failed"  # provisioning or runtime failure; frees the uniqueness slot


# Occupies the (user, product, model_type) uniqueness slot. Mirrors the migration
# 039 partial-index predicate `WHERE status NOT IN ('removed', 'failed')` — the two
# must always agree; see TERMINAL_DEPLOYMENT_STATUSES below for the other half.
LIVE_DEPLOYMENT_STATUSES: frozenset[DeploymentStatus] = frozenset(
    {DeploymentStatus.deploying, DeploymentStatus.active, DeploymentStatus.removing}
)

# Frees the (user, product, model_type) uniqueness slot. Mirrors the migration 039
# partial-index predicate `WHERE status NOT IN ('removed', 'failed')` on
# ix_gpu_session_deployments_live_user_model — see LIVE_DEPLOYMENT_STATUSES above.
TERMINAL_DEPLOYMENT_STATUSES: frozenset[DeploymentStatus] = frozenset(
    {DeploymentStatus.removed, DeploymentStatus.failed}
)


class CommandStatus(StrEnum):
    """Lifecycle states for one gpu_session_commands row (P3)."""

    queued = "queued"  # created, waiting to be claimed by the node agent
    claimed = "claimed"  # handed to an agent; deadline_at is armed
    succeeded = "succeeded"  # paired operation reached a succeeded terminal event
    failed = "failed"  # paired operation reached a failed terminal event
    expired = "expired"  # claimed past deadline_at with no terminal event
    cancelled = "cancelled"  # session tore down while queued/claimed (D31)


# Mirrors migration 040's ix_gpu_session_commands_one_claimed (status = 'claimed')
# and ix_gpu_session_commands_queue (status = 'queued') partial-index predicates —
# every status outside those two is terminal, and the two frozensets must always
# stay complementary.
TERMINAL_COMMAND_STATUSES: frozenset[CommandStatus] = frozenset(
    {
        CommandStatus.succeeded,
        CommandStatus.failed,
        CommandStatus.expired,
        CommandStatus.cancelled,
    }
)


class RuntimeState(StrEnum):
    """Per-user runtime state of an on-demand model deployment."""

    none = "none"  # no live deployment occupying this model's slot
    provisioning = "provisioning"  # pending / provisioning / resuming
    active = "active"  # deployment ready to generate
    suspended = "suspended"  # active deployment held while a restart drains
    removing = "removing"  # deployment is being torn down
    paused = "paused"  # session paused — needs resume
    stale = "stale"  # session was active, now unreachable
    stopping = "stopping"  # teardown in progress


def runtime_state_from_session_status(status: GpuSessionStatus) -> RuntimeState:
    """Map a GpuSessionStatus to its deployment-independent RuntimeState."""
    match status:
        case GpuSessionStatus.active:
            return RuntimeState.active
        case GpuSessionStatus.pending | GpuSessionStatus.provisioning | GpuSessionStatus.resuming:
            return RuntimeState.provisioning
        case GpuSessionStatus.paused:
            return RuntimeState.paused
        case GpuSessionStatus.stale:
            return RuntimeState.stale
        case GpuSessionStatus.stopping:
            return RuntimeState.stopping
        case GpuSessionStatus.stopped | GpuSessionStatus.failed:
            return RuntimeState.none


class SupportedLocale(StrEnum):
    """Supported UI/email locales.

    Add new locales here AND create corresponding email template directories simultaneously.
    """

    EN = "en"  # English
    RU = "ru"  # Russian
    SR = "sr"  # Serbian (Latin)


class NotificationClass(StrEnum):
    """Admin-facing ops notification classes.

    Adding a new class means, all in one commit: a member here + a mapping
    branch in telegram/mapping.py + a catalog entry in
    admin_notifications.py's ``_CATALOG_DESCRIPTIONS`` + a scope decision —
    add it to ``PLATFORM_SCOPED_NOTIFICATION_CLASSES`` below if it isn't
    tied to a single product. Skipping that last step silently filters the
    notification out for every recipient (see the frozenset's docstring).
    No schema change.
    """

    USER_REGISTERED = "user.registered"
    GENERATION_CREATED = "generation.created"
    GPU_NODE_STARTED = "gpu_node.started"
    GENERATION_FAILED = "generation.failed"
    PROVIDER_AUTHENTICATION_FAILED = "provider_authentication.failed"
    HEALTH_DEGRADED = "health.degraded"
    HEALTH_RESTORED = "health.restored"
    TOKEN_REVOCATION_FAILED = "token_revocation.failed"  # noqa: S105
    PUSH_SUBSCRIPTIONS_CLEANUP_FAILED = "push_subscriptions.cleanup_failed"
    FEEDBACK_SUBMITTED = "feedback.submitted"
    VIDEO_TASK_ORPHANED = "video_task.orphaned"
    VIDEO_TASK_RECEIPT_UNRECORDED = "video_task.receipt_unrecorded"
    SIGNUP_BONUS_HELD = "signup_bonus.held"


# Platform-scoped classes are delivered to every subscribed admin/superadmin
# regardless of product — the right scope for events that describe the
# health/safety of the whole platform rather than any single product (e.g.
# health transitions, revocation-backend degradation). Every other class is
# product-scoped: delivered only to recipients whose product matches the
# event's product_id.
PLATFORM_SCOPED_NOTIFICATION_CLASSES: Final[frozenset[NotificationClass]] = frozenset(
    {
        NotificationClass.HEALTH_DEGRADED,
        NotificationClass.HEALTH_RESTORED,
        NotificationClass.PROVIDER_AUTHENTICATION_FAILED,
        NotificationClass.TOKEN_REVOCATION_FAILED,
        NotificationClass.PUSH_SUBSCRIPTIONS_CLEANUP_FAILED,
    }
)


class AcceptedTaskReceiptStatus(StrEnum):
    """Lifecycle of an ``accepted_task_receipts`` row (an upstream task no job references)."""

    PENDING = "pending"
    """Recorded; either an in-flight request still holds the row lock, or it is an orphan
    the reconciler has not resolved yet."""
    CANCELLED = "cancelled"
    """The upstream task was cancelled (immediately, or by the reconciler)."""
    ABSORBED = "absorbed"
    """The upstream task could not be cancelled and is left to finish; never charged to the user."""


class OAuthResult(StrEnum):
    """Outcome carried in the OAuth callback redirect fragment (``result=``)."""

    LOGIN = "login"
    SIGNUP = "signup"
    ERROR = "error"


class OAuthErrorCode(StrEnum):
    """Wire error codes of the OAuth flow (fragment ``error=`` and JSON ``error``)."""

    OAUTH_CANCELLED = "oauth_cancelled"  # provider returned error=access_denied
    OAUTH_FAILED = "oauth_failed"  # token endpoint / id_token verification failure
    FLOW_EXPIRED = "flow_expired"  # state unknown/consumed, binding or product mismatch
    EMAIL_UNVERIFIED = "email_unverified"  # provider says email_verified != true
    ACCOUNT_INACTIVE = "account_inactive"
    IDENTITY_CONFLICT = "identity_conflict"  # user already linked to a different subject
    INVALID_HANDOFF = "invalid_handoff"
    INVALID_SIGNUP_TICKET = "invalid_signup_ticket"


# ---------------------------------------------------------------------------
# Connected external accounts (src/api/services/external_accounts)
# ---------------------------------------------------------------------------


class ExternalProvider(StrEnum):
    """A third-party service a user can connect their own account of.

    The CHECK on ``external_account_links.provider`` is generated from this enum; the value also
    prefixes the provider's error codes (``suno_not_connected``).
    """

    SUNO = "suno"


class ExternalLinkStatus(StrEnum):
    """Whether a connected account's tokens still work (CHECK on ``external_account_links``)."""

    ACTIVE = "active"
    REAUTH_REQUIRED = "reauth_required"
    """The provider refused the refresh token: the user has to connect again."""


class SunoLinkErrorCode(StrEnum):
    """``#suno_error=`` of the redirect that ends a failed Suno connect flow."""

    INVALID_STATE = "invalid_state"
    BINDING_MISMATCH = "binding_mismatch"
    ACCESS_DENIED = "access_denied"
    SCOPE_DENIED = "suno_scope_denied"
    ACCOUNT_INACTIVE = "account_inactive"
    UNAVAILABLE = "suno_unavailable"
    INTERNAL_ERROR = "internal_error"


class SunoGenerationStatus(StrEnum):
    """A Suno generation job (CHECK on ``studio_suno_generations.status``):
    ``queued → submitted → succeeded | failed``, or ``queued → failed``."""

    QUEUED = "queued"
    """Accepted by Apex; not yet accepted by Suno."""
    SUBMITTED = "submitted"
    """Suno accepted it and made its songs; Apex polls until they settle."""
    SUCCEEDED = "succeeded"
    """Every song settled and at least one is complete."""
    FAILED = "failed"
    """It ended without a complete song; ``error_code`` says why. Songs already made stay."""

    @classmethod
    def active(cls) -> tuple[SunoGenerationStatus, ...]:
        """Statuses the worker still acts on (the per-user active cap counts these)."""
        return (cls.QUEUED, cls.SUBMITTED)


class SunoSongStatus(StrEnum):
    """One song of a generation (CHECK on ``studio_suno_songs.status``)."""

    PENDING = "pending"
    """Suno has not started producing audio (``submitted`` or ``queued`` at Suno)."""
    STREAMING = "streaming"
    """Suno is producing it; it can already be listened to."""
    COMPLETE = "complete"
    ERROR = "error"

    @classmethod
    def settled(cls) -> tuple[SunoSongStatus, ...]:
        """Statuses a song never leaves: the worker stops polling it."""
        return (cls.COMPLETE, cls.ERROR)


class SunoVoiceSource(StrEnum):
    """Where a generation's voice came from (CHECK on ``studio_suno_generations.voice_source``)."""

    ARTIST = "artist"
    """The project artist's default voice (the request named none)."""
    REQUEST = "request"
    NONE = "none"
    """No voice was sent."""


class SunoGenerationErrorCode(StrEnum):
    """Every ``error_code`` the Suno generation worker writes (contract §18 lists them all).

    ``suno_model_not_allowed`` and ``suno_voice_not_ready`` are reserved: Suno answers both with a
    ``400`` whose machine code has not been recorded yet, so until a recorded fixture shows it
    such a refusal is the honest ``suno_request_refused``.
    """

    INSUFFICIENT_CREDITS = "suno_insufficient_credits"
    FEATURE_NOT_ON_PLAN = "suno_feature_not_on_plan"
    MODEL_NOT_ALLOWED = "suno_model_not_allowed"
    VOICE_NOT_FOUND = "suno_voice_not_found"
    VOICE_NOT_READY = "suno_voice_not_ready"
    REQUEST_REFUSED = "suno_request_refused"
    RATE_LIMITED = "suno_rate_limited"
    UNAVAILABLE = "suno_unavailable"
    REAUTH_REQUIRED = "suno_reauth_required"
    NOT_CONNECTED = "suno_not_connected"
    SCOPE_REQUIRED = "suno_scope_required"
    GENERATION_FAILED = "suno_generation_failed"
    """Every song ended ``error``."""
    GENERATION_TIMEOUT = "suno_generation_timeout"
    """Not submitted before the submit deadline, or not settled before the generation deadline."""
    INTERNAL_ERROR = "internal_error"


# ---------------------------------------------------------------------------
# Media Project Studio (src/studio) — values are wire-stable and CHECK-constrained
# ---------------------------------------------------------------------------


class StudioReleaseKind(StrEnum):
    """What a studio project releases."""

    SINGLE = "single"
    EP = "ep"
    ALBUM = "album"


class StudioDocumentKind(StrEnum):
    """The two independently versioned documents of a track."""

    PLAN = "plan"
    LYRICS = "lyrics"


class StudioDocumentOrigin(StrEnum):
    """Who produced a document version."""

    USER = "user"
    LLM = "llm"  # written by the planner (P2); declared now so the CHECK needs no migration
    IMPORT = "import"  # written by the Suno-text importer (P1b); same reason


class StudioTrackAudioOrigin(StrEnum):
    """Where a track's audio version came from.

    ``suno``: imported from the user's own Suno library (the version then names the song).
    ``generated`` joins in S2b (a new CHECK member then).
    """

    UPLOAD = "upload"
    SUNO = "suno"


class StudioTimelineOrigin(StrEnum):
    """Who produced a realized timeline version of an audio version (S3a).

    ``aligner`` is declared for S3b (automatic alignment); nothing writes it yet. There is no
    ``import`` origin: nothing produces one.
    """

    USER = "user"
    ALIGNER = "aligner"


class AudioAnalysisSource(StrEnum):
    """Who analyzed a library audio asset."""

    SUNO = "suno"
    APEX = "apex"


class AudioAnalysisJobKind(StrEnum):
    """What an audio-analysis job computes (``audio_analysis_jobs.kind``).

    Only ``musical`` (beats, bar positions, downbeats, tempo, meter, key) exists. A later kind
    (mastering) adds a value here and its own analyzer; it does not widen this one.
    """

    MUSICAL = "musical"


class AudioAnalysisJobStatus(StrEnum):
    """An analysis job's life: ``queued -> running -> succeeded | failed``, terminal once.

    A swept lease can take ``running`` back to ``queued`` while attempts remain.
    """

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"

    @classmethod
    def active(cls) -> tuple[AudioAnalysisJobStatus, ...]:
        """Not finished: at most one such job exists per asset and kind."""
        return (cls.QUEUED, cls.RUNNING)


class AudioAnalysisErrorCode(StrEnum):
    """Why an analysis job failed (``audio_analysis_jobs.error_code``). Nothing is charged."""

    INPUT_MISSING = "input_missing"
    DECODE_FAILED = "decode_failed"
    AUDIO_TOO_LONG = "audio_too_long"
    NO_BEATS_FOUND = "no_beats_found"
    TIMEOUT = "timeout"
    ANALYSIS_FAILED = "analysis_failed"
    ATTEMPTS_EXHAUSTED = "attempts_exhausted"
    ANALYZER_UNAVAILABLE = "analyzer_unavailable"


class StudioStoryboardOrigin(StrEnum):
    USER = "user"
    DIRECTOR = "director"


class StudioTakeStatus(StrEnum):
    """What a take owns of its own state (S4b-6). Everything after ``submitted`` is the job's."""

    QUEUED = "queued"
    SUBMITTED = "submitted"
    FAILED = "failed"


class StudioTakeMode(StrEnum):
    """How a take is rendered: from the shot cast's reference images, or from text alone."""

    R2V = "r2v"
    T2V = "t2v"


class StudioTakePromptSource(StrEnum):
    """Who wrote the prompt a take sent: the server template, the user, or the "AI" rewrite."""

    TEMPLATE = "template"
    EDITED = "edited"
    AI = "ai"


class StudioTakeErrorCode(StrEnum):
    """Why a take failed before a job existed (``studio_shot_takes.error_code``)."""

    INSUFFICIENT_TOKENS = "insufficient_tokens"
    MODEL_NOT_ALLOWED = "model_not_allowed"
    REFERENCE_MISSING = "reference_missing"
    SUBMIT_TIMEOUT = "submit_timeout"
    INVALID_REQUEST = "invalid_request"
    INTERNAL_ERROR = "internal_error"


class UploadOrigin(StrEnum):
    """Who made a library upload (``user_images.origin``); derivatives carry their parent's."""

    UPLOAD = "upload"
    """The user's own upload."""
    STUDIO_FINAL_CUT = "studio_final_cut"
    """A music video the studio assembled from picked takes and the song."""


class StudioFinalCutStatus(StrEnum):
    """A final cut's life: ``queued -> running -> completed | failed``, terminal once."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"

    @classmethod
    def in_flight(cls) -> tuple[StudioFinalCutStatus, ...]:
        """Paid and not finished: blocks deleting the cut, its audio version and its track."""
        return (cls.QUEUED, cls.RUNNING)


class StudioFinalCutErrorCode(StrEnum):
    """Why a final cut failed (``studio_final_cuts.error_code``); its price is refunded."""

    INPUT_MISSING = "input_missing"
    MEDIA_FAILED = "media_failed"
    ASSEMBLY_TIMEOUT = "assembly_timeout"
    TOO_LARGE = "too_large"
    INTERNAL_ERROR = "internal_error"


class StudioFinalCutShotReason(StrEnum):
    """Why a shot keeps a storyboard from being cut."""

    NO_PICK = "no_pick"
    PICK_OUT_OF_DATE = "pick_out_of_date"
    """The shot was edited (or got longer) after its picked take was rendered."""
    TAKE_UNAVAILABLE = "take_unavailable"
    """The picked take's video is gone."""


class StudioFinalCutProblemCode(StrEnum):
    """What a final-cut quote says stands in the way."""

    STORYBOARD_INCOMPLETE = "storyboard_incomplete"
    SHOTS_NOT_READY = "shots_not_ready"
    TOO_LARGE = "too_large"


class StudioTimedLyricsFormat(StrEnum):
    """A lyric file a realized timeline can be exported as."""

    LRC = "lrc"
    SRT = "srt"


class StudioIncompatibleLyricsPolicy(StrEnum):
    """What a plan create does when the track's current lyrics no longer fit the new plan."""

    REJECT = "reject"
    DETACH = "detach"


class StudioSectionKind(StrEnum):
    """Structural role of a plan section."""

    INTRO = "intro"
    VERSE = "verse"
    PRE_CHORUS = "pre_chorus"
    CHORUS = "chorus"
    POST_CHORUS = "post_chorus"
    HOOK = "hook"
    BRIDGE = "bridge"
    BUILD = "build"
    DROP = "drop"
    BREAKDOWN = "breakdown"
    INSTRUMENTAL = "instrumental"
    INTERLUDE = "interlude"
    OUTRO = "outro"


class StudioExportTarget(StrEnum):
    """Third-party tool a track can be rendered for."""

    SUNO = "suno"


class StudioMemoryStatus(StrEnum):
    """Whether an artist memory is offered to planner runs (``archived`` is kept but never used)."""

    ACTIVE = "active"
    ARCHIVED = "archived"


class StudioMemoryOrigin(StrEnum):
    """Who wrote an artist memory. ``chat`` is declared now so the CHECK needs no later migration."""

    USER = "user"
    CHAT = "chat"  # written through the artist chat (P2c); the memory API only ever writes ``user``


class StudioRunKind(StrEnum):
    """What a Studio run produces."""

    PLAN = "plan"
    LYRICS = "lyrics"
    REVISE_LYRICS = "revise_lyrics"
    STORYBOARD = "storyboard"
    SHOT_PROMPT = "shot_prompt"
    """A rewrite of one storyboard shot's video prompt (S4b-11). Its result is text
    (``result_text``), never a version, and it does not hold the track: one may run per shot of a
    storyboard, beside the track's own one active run."""
    PROMO = "promo"
    """Draft a track's caption and story as ``result_promo``, never a version. It does not hold
    the track: one active promo may run beside the track's other runs."""


class StudioRunStatus(StrEnum):
    """Lifecycle of a planner run: ``queued → running → succeeded | failed``; ``queued → cancelled``."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @classmethod
    def active(cls) -> frozenset[StudioRunStatus]:
        """Statuses in which a run still holds its track (one such run per track)."""
        return frozenset({cls.QUEUED, cls.RUNNING})

    @classmethod
    def terminal(cls) -> frozenset[StudioRunStatus]:
        """Statuses a run never leaves."""
        return frozenset({cls.SUCCEEDED, cls.FAILED, cls.CANCELLED})


class StudioRunStage(StrEnum):
    """Where a ``running`` run is. Informational; ``status`` is authoritative."""

    CONTEXT = "context"
    DRAFTING = "drafting"
    VALIDATING = "validating"
    REVISING = "revising"
    SAVING = "saving"


class StudioChatRole(StrEnum):
    """Who wrote a chat message (artist chat, S1-P2c)."""

    USER = "user"
    ARTIST = "artist"


class StudioChatMessageStatus(StrEnum):
    """A chat message is written once: a user message is born ``complete``; an artist message is
    ``pending`` while its reply streams and ends ``complete`` or ``failed`` (terminal once)."""

    PENDING = "pending"
    COMPLETE = "complete"
    FAILED = "failed"


class StudioMemoryDraftStatus(StrEnum):
    """Lifecycle of a memory draft (an LLM job over a chat message): terminal once."""

    PENDING = "pending"
    COMPLETE = "complete"
    FAILED = "failed"


class StudioUsageKind(StrEnum):
    """What one row of the studio's usage ledger accounts for (hourly limits, S1-P2c R2).

    One member per kind of accepted job that is limited per hour: the priced LLM jobs, the Suno
    song and cover imports (SL-8, S5b) and the Suno generations (SG-9). Cover imports count toward
    the Suno import limit. The CHECK on ``studio_usage.kind`` is generated from this enum.
    """

    CHAT_MESSAGE = "chat_message"
    MEMORY_DRAFT = "memory_draft"
    RUN = "run"
    SUNO_IMPORT = "suno_import"
    SUNO_GENERATION = "suno_generation"
    SUNO_COVER_IMPORT = "suno_cover_import"

    @classmethod
    def suno_imports(cls) -> tuple[StudioUsageKind, ...]:
        """The kinds that count towards ``SUNO_IMPORTS_PER_USER_PER_HOUR``."""
        return (cls.SUNO_IMPORT, cls.SUNO_COVER_IMPORT)

    @classmethod
    def suno_generations(cls) -> tuple[StudioUsageKind, ...]:
        """The kinds that count towards ``SUNO_GENERATIONS_PER_USER_PER_HOUR``."""
        return (cls.SUNO_GENERATION,)

    @classmethod
    def chat(cls) -> tuple[StudioUsageKind, ...]:
        """The kinds that share the chat's hourly budget (``STUDIO_CHAT_JOBS_PER_USER_PER_HOUR``)."""
        return (cls.CHAT_MESSAGE, cls.MEMORY_DRAFT)

    @classmethod
    def runs(cls) -> tuple[StudioUsageKind, ...]:
        """The kinds that count towards ``STUDIO_RUNS_PER_USER_PER_HOUR``."""
        return (cls.RUN,)


class McpTokenKind(StrEnum):
    """What a stored MCP OAuth token may be used for."""

    ACCESS = "access"
    REFRESH = "refresh"


class McpGrantRevokedReason(StrEnum):
    """Why an MCP OAuth grant (a user's connected app) was revoked."""

    USER_DISCONNECTED = "user_disconnected"
    SUPERSEDED = "superseded"
    SESSIONS_TERMINATED = "sessions_terminated"
    REFRESH_REUSE = "refresh_reuse"
    CLIENT_REVOKED = "client_revoked"
