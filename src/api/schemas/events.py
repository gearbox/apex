"""Real-time event schemas for SSE / future WebSocket delivery."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

import msgspec

from src.api.schemas.operation import OperationResponse
from src.core.enums import DeploymentStatus, GpuSessionStatus, ModelType, NotificationLevel

# The operation-updated SSE payload is the REST projection verbatim. Keeping
# this alias at the event boundary makes the one-payload contract explicit for
# generated-schema consumers as well as the publisher.
type OperationUpdatedPayload = OperationResponse


class EventType(StrEnum):
    """Server-sent event types.

    SSE delivery is lossy: Redis pub/sub does not replay frames sent while a
    client is disconnected. Clients must refetch ``GET /v1/sessions/{id}`` on
    every connect/reconnect, apply ``gpu_session.operation_updated`` only when
    its ``revision`` is strictly greater than the cached revision for that
    operation id, and treat REST as the complete fallback. Frames can arrive
    out of order after reconnect. Every durable change to ``OperationResponse``
    — node telemetry, command timeout, cancellation, or lifecycle cascade —
    produces a newer ``gpu_session.operation_updated`` frame.

    Upsert every ``operation_updated`` frame into an operation cache keyed by
    operation id whenever its ``revision`` is strictly greater than the cached
    revision, before resolving any deployment association. Never discard a
    newer operation because no cached deployment references it yet. Deployment
    cards and ``session.bootstrap_operation`` then render from that cache by
    id, never by ``deployment_id``. ``operation_updated`` is authoritative
    incremental state; ``status_changed`` and ``deployment_status_changed`` are
    invalidation signals that trigger a session-detail and provider refetch.
    ``deployment_id`` is an optional informational direct target: it may
    identify the primary deployment for ``session_bootstrap``, and may be null
    for operations that govern multiple deployments or the whole session. It
    must never be used for routing.
    """

    JOB_STATUS_CHANGED = "job.status_changed"
    JOB_PROGRESS = "job.progress"
    BALANCE_UPDATED = "balance.updated"
    SYSTEM_NOTIFICATION = "system.notification"
    GPU_SESSION_STATUS_CHANGED = "gpu_session.status_changed"
    GPU_SESSION_CREDIT_WARNING = "gpu_session.credit_warning"
    GPU_DEPLOYMENT_STATUS_CHANGED = "gpu_session.deployment_status_changed"
    GPU_SESSION_OPERATION_UPDATED = "gpu_session.operation_updated"
    STUDIO_RUN_UPDATED = "studio.run.updated"
    STUDIO_CHAT_DELTA = "studio.chat.delta"
    STUDIO_CHAT_MESSAGE_UPDATED = "studio.chat.message.updated"
    STUDIO_MEMORY_DRAFT_UPDATED = "studio.memory_draft.updated"
    STUDIO_SUNO_GENERATION_UPDATED = "studio.suno_generation.updated"
    STUDIO_TAKE_UPDATED = "studio.take.updated"
    STUDIO_FINAL_CUT_UPDATED = "studio.final_cut.updated"
    STUDIO_AUDIO_ANALYSIS_UPDATED = "studio.audio_analysis.updated"


# --- Payloads ---


class JobStatusPayload(msgspec.Struct, kw_only=True):
    job_id: UUID
    status: str
    previous_status: str
    generation_type: str
    provider: str
    failure_code: str | None = None
    # Public-safe failure text only; never GenerationJob.error_message.
    error_message: str | None = None


class JobProgressPayload(msgspec.Struct, kw_only=True):
    job_id: UUID
    progress_pct: int  # 0 to 100
    generation_type: str


class BalanceUpdatedPayload(msgspec.Struct, kw_only=True):
    account_id: UUID
    balance: int
    delta: int
    transaction_type: str


class SystemNotificationPayload(msgspec.Struct, kw_only=True):
    level: NotificationLevel
    title: str
    message: str
    expires_at: datetime | None = None


class GpuSessionStatusPayload(msgspec.Struct, kw_only=True):
    """Emitted on every GPU session state transition."""

    session_id: UUID
    status: GpuSessionStatus
    # ``none`` is the creation-only sentinel: there was no persisted prior
    # session status before the initial ``pending`` transition.
    previous_status: GpuSessionStatus | Literal["none"]
    tunnel_hostname: str | None = None
    error_message: str | None = None
    reason: str | None = None


class GpuDeploymentStatusPayload(msgspec.Struct, kw_only=True):
    """Emitted on every P4 deployment state change: attach, provision progress,
    pending_restart, restart, activation, removal. The frontend's four-step story
    (downloading, waiting to restart, restarting, ready) is built entirely from
    ``status`` + ``pending_restart`` + ``routing_suspended`` + the current
    operation's phase/progress from ``gpu_session.operation_updated``. The
    second step is the one that looks like a hang if the client cannot see it."""

    deployment_id: UUID
    session_id: UUID
    model_type: ModelType
    status: DeploymentStatus
    pending_restart: bool
    routing_suspended: bool
    operation_id: UUID | None = None
    """The operation currently governing this deployment's progress: its
    provision_operation_id while deploying, else its restart_operation_id
    while pending_restart, else None."""
    error_message: str | None = None


class GpuSessionCreditWarningPayload(msgspec.Struct, kw_only=True):
    """Emitted when a GPU session balance falls below warning thresholds."""

    session_id: UUID
    level: NotificationLevel
    minutes_remaining: int
    terminate_at: datetime | None
    balance: int


class StudioRunUpdatedPayload(msgspec.Struct, kw_only=True):
    """Emitted after every committed status or stage change of a studio planner run.

    ``revision`` strictly increases with every change; a client applies a frame only when its
    ``revision`` is greater than the cached one (delivery is lossy, ``GET /v1/studio/runs/{id}``
    is the fallback). Carries ids and codes only - never the brief, the prompts or model output.
    """

    run_id: UUID
    track_id: UUID
    kind: str
    status: str
    stage: str | None
    revision: int
    error_code: str | None = None


class StudioTakeUpdatedPayload(msgspec.Struct, kw_only=True):
    """Emitted after a take's own state changes: queued, submitted (its job exists) or failed.

    What happens to the job afterwards (running, completed ...) is announced by the ordinary
    ``job.status_changed`` frames of ``job_id``. Ids, a status and a code only - never the prompt.
    Delivery is lossy: ``GET /v1/studio/storyboards/{id}/shots`` is the fallback.
    """

    take_id: UUID
    audio_version_id: UUID
    shot_id: UUID
    status: str
    job_id: UUID | None = None
    error_code: str | None = None


class StudioFinalCutUpdatedPayload(msgspec.Struct, kw_only=True):
    """Emitted after every committed status change of a studio final cut.

    Ids, a status and a code only. Delivery is lossy: ``GET /v1/studio/final-cuts/{id}`` is the
    fallback.
    """

    final_cut_id: UUID
    audio_version_id: UUID
    status: str
    error_code: str | None = None
    video_id: UUID | None = None
    """The library upload, once ``completed``."""


class StudioAudioAnalysisUpdatedPayload(msgspec.Struct, kw_only=True):
    """Emitted after every committed status change of an audio-analysis job.

    Ids, a status and a code only: no storage key and no analysis content. Delivery is lossy:
    ``GET /v1/studio/audio-analysis-jobs/{id}`` is the fallback.
    """

    job_id: UUID
    audio_version_id: UUID | None
    """The audio version the job was requested from; ``null`` once that version is deleted."""
    status: str
    error_code: str | None = None
    analysis_id: UUID | None = None
    """The stored analysis, once ``succeeded``."""


class StudioChatDeltaPayload(msgspec.Struct, kw_only=True):
    """A piece of an artist reply that is being written (``studio.chat.delta``).

    ``text`` is the artist's words - user-visible content: published on the owner's channel only
    and never logged. A client appends deltas of one ``message_id`` in ``seq`` order (1, 2, 3 ...,
    no gaps); on a gap, or when ``studio.chat.message.updated`` reports a newer ``revision``, it
    reloads the message with ``GET /v1/studio/chat-messages/{id}``. Delivery is lossy.
    """

    chat_id: UUID
    message_id: UUID
    seq: int
    text: str


class StudioChatMessageUpdatedPayload(msgspec.Struct, kw_only=True):
    """A chat message changed status (``studio.chat.message.updated``): ids and a status only.

    Sent when the artist message is created ``pending`` and when it ends ``complete`` or
    ``failed``; the text is read with ``GET`` (never carried here).
    """

    chat_id: UUID
    message_id: UUID
    status: str
    revision: int


class SunoSongStatePayload(msgspec.Struct, kw_only=True):
    id: UUID
    status: str


class SunoGenerationUpdatedPayload(msgspec.Struct, kw_only=True):
    """A Suno generation, or one of its songs, changed (``studio.suno_generation.updated``).

    ``revision`` strictly increases with every change; a client applies a frame only when its
    ``revision`` is greater than the cached one, and reads the generation with
    ``GET /v1/studio/suno-generations/{id}`` (delivery is lossy). Ids, statuses and codes only:
    never a title, a URL or the text that was sent.
    """

    generation_id: UUID
    track_id: UUID
    status: str
    revision: int
    error_code: str | None = None
    songs: list[SunoSongStatePayload] = msgspec.field(default_factory=list)


class StudioMemoryDraftUpdatedPayload(msgspec.Struct, kw_only=True):
    """A memory draft changed status (``studio.memory_draft.updated``): ids and a status only."""

    draft_id: UUID
    chat_id: UUID
    source_message_id: UUID
    status: str
    revision: int


# --- Envelope ---

# Wire format: payload is stored as pre-encoded JSON bytes (msgspec.Raw) to avoid
# union-decoding ambiguity. Callers encode the concrete payload before wrapping it.


class EventEnvelope(msgspec.Struct, kw_only=True):
    """Wire format for all events. Serialized to JSON over SSE."""

    event_type: EventType
    payload: msgspec.Raw
    timestamp: datetime
    event_id: str  # Monotonic ID for SSE Last-Event-ID reconnection


# --- SSE auth ticket ---


class SSETicketResponse(msgspec.Struct, kw_only=True):
    ticket: str


# --- Admin broadcast request ---


class SystemBroadcastRequest(msgspec.Struct, forbid_unknown_fields=True, kw_only=True):
    level: NotificationLevel
    title: str
    message: str
    expires_at: datetime | None = None
