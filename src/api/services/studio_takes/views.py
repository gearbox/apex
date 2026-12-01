"""Reading a take: what its row and its job say together (S4b-6).

A take owns ``queued`` / ``submitted`` / ``failed``; anything after ``submitted`` is the job's own
status, joined and never copied. Whether a take is *expired* or *in flight* is derived from that
join here, once, for the request side, the list and the guards.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.api.schemas.studio_takes import TakeDetailOut, TakeOut, TakeOutputOut
from src.api.services.media import OUTPUT_PREFIX
from src.core.enums import (
    JobStatus,
    StudioTakeErrorCode,
    StudioTakeMode,
    StudioTakePromptSource,
    StudioTakeStatus,
)
from src.studio.takes import TakeView, take_usable

if TYPE_CHECKING:
    from src.db.models.studio import StudioShotTake
    from src.db.repositories.studio_takes import TakeRow
    from src.studio.storyboard import Shot

__all__ = [
    "take_detail",
    "take_expired",
    "take_in_flight",
    "take_out",
    "take_output",
    "take_view",
]

_IN_FLIGHT = frozenset(status.value for status in JobStatus.in_flight())


def take_expired(row: TakeRow) -> bool:
    """The take was sent but its video is gone: its job was deleted, or it completed and the
    output was swept, or its retention ran out."""
    take = row.take
    if take.status != StudioTakeStatus.SUBMITTED.value:
        return False
    if take.job_id is None or row.job_is_deleted:
        return True
    return row.job_status == JobStatus.COMPLETED.value and (
        row.output_id is None or row.output_expired
    )


def take_in_flight(row: TakeRow) -> bool:
    """Waiting to be sent, or sent and its job is still working."""
    take = row.take
    if take.status == StudioTakeStatus.QUEUED.value:
        return True
    return take.status == StudioTakeStatus.SUBMITTED.value and row.job_status in _IN_FLIGHT


def take_ready(row: TakeRow) -> bool:
    """A finished, available video: sent, its job completed, an output that has not expired."""
    take = row.take
    return (
        take.status == StudioTakeStatus.SUBMITTED.value
        and row.job_status == JobStatus.COMPLETED.value
        and not row.job_is_deleted
        and row.output_id is not None
        and not row.output_expired
    )


def take_view(row: TakeRow) -> TakeView:
    """The facts :func:`~src.studio.takes.take_usable` reads."""
    take = row.take
    return TakeView(
        shot_id=take.shot_id,
        fingerprint=take.fingerprint,
        duration_s=take.duration_s,
        job_completed=take.status == StudioTakeStatus.SUBMITTED.value
        and row.job_status == JobStatus.COMPLETED.value
        and not row.job_is_deleted,
        has_output=row.output_id is not None,
        expired=take_expired(row),
    )


def take_output(row: TakeRow) -> TakeOutputOut | None:
    """The video, if there is one to show."""
    if row.output_id is None or take_expired(row):
        return None
    return TakeOutputOut(id=row.output_id, content_url=f"{OUTPUT_PREFIX}/{row.output_id}")


def _error_code(take: StudioShotTake) -> StudioTakeErrorCode | None:
    return StudioTakeErrorCode(take.error_code) if take.error_code is not None else None


def take_out(row: TakeRow, *, shot: Shot, fingerprint: str) -> TakeOut:
    """A take as the shots list shows it, against the storyboard's current ``shot``."""
    take = row.take
    return TakeOut(
        id=take.id,
        shot_id=take.shot_id,
        status=StudioTakeStatus(take.status),
        job_status=row.job_status,
        usable=take_usable(take_view(row), shot, fingerprint),
        stale=take.fingerprint != fingerprint,
        expired=take_expired(row),
        mode=StudioTakeMode(take.mode),
        duration_s=take.duration_s,
        resolution=take.resolution,
        prompt_source=StudioTakePromptSource(take.prompt_source),
        in_library=row.job_status is not None and not row.hidden_from_library,
        output=take_output(row),
        error_code=_error_code(take),
        created_at=take.created_at,
    )


def take_detail(row: TakeRow) -> TakeDetailOut:
    """One take with its prompt (the owner's own text)."""
    take = row.take
    return TakeDetailOut(
        id=take.id,
        audio_version_id=take.audio_version_id,
        shot_id=take.shot_id,
        storyboard_id=take.storyboard_id,
        fingerprint=take.fingerprint,
        status=StudioTakeStatus(take.status),
        job_status=row.job_status,
        expired=take_expired(row),
        mode=StudioTakeMode(take.mode),
        duration_s=take.duration_s,
        resolution=take.resolution,
        aspect_ratio=take.aspect_ratio,
        prompt=take.prompt,
        prompt_source=StudioTakePromptSource(take.prompt_source),
        reference_count=take.reference_count,
        quoted_tokens=take.quoted_tokens,
        in_library=row.job_status is not None and not row.hidden_from_library,
        output=take_output(row),
        error_code=_error_code(take),
        created_at=take.created_at,
    )
