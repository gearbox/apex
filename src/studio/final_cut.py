"""The pure core of the final cut: the frame plan, the output sizes, the plan's identity, readiness.

This module does no I/O and imports nothing from ``src.api``, ``src.db`` or ``src.integrations``.

* **Frame-exact spans.** ``frame_at`` rounds a time to a frame of the 30 fps grid, and a segment
  holds the frames between the frames of its shot's two ends. The segments therefore add up to the
  frame of the song's end with no drift, whatever the number of shots.
* **Fixed sizes.** Every (aspect ratio, resolution) has one even size and every resolution one
  ``maxrate``, which bounds the file before anything is encoded or billed.
* **The plan is the cut.** ``plan_hash`` covers everything that decides the bytes, so the same plan
  asked for again is the same cut.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

from src.core.enums import StudioFinalCutShotReason, VideoResolution
from src.studio.takes import iter_shots, shot_fingerprint, take_usable

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from src.studio.storyboard import AspectRatio, StoryboardDocument
    from src.studio.takes import TakeView

__all__ = [
    "FINAL_CUT_AUDIO_BPS",
    "FINAL_CUT_DIMENSIONS",
    "FINAL_CUT_ENCODER_VERSION",
    "FINAL_CUT_FPS",
    "FINAL_CUT_MAXRATE_BPS",
    "CutShot",
    "Segment",
    "ShotProblem",
    "default_resolution",
    "estimated_max_bytes",
    "frame_at",
    "plan_from_json",
    "plan_hash",
    "plan_segments",
    "plan_to_json",
    "readiness",
]

FINAL_CUT_FPS: Final = 30
"""The cut's constant frame rate (Wan renders at a fixed 30 fps)."""
FINAL_CUT_ENCODER_VERSION: Final = 1
"""Bump when the encoder arguments change what comes out: it is part of ``plan_hash``."""
FINAL_CUT_AUDIO_BPS: Final = 192_000

FINAL_CUT_DIMENSIONS: Final[Mapping[tuple[AspectRatio, VideoResolution], tuple[int, int]]] = (
    MappingProxyType(
        {
            ("16:9", VideoResolution.RES_480P): (854, 480),
            ("16:9", VideoResolution.RES_720P): (1280, 720),
            ("16:9", VideoResolution.RES_1080P): (1920, 1080),
            ("9:16", VideoResolution.RES_480P): (480, 854),
            ("9:16", VideoResolution.RES_720P): (720, 1280),
            ("9:16", VideoResolution.RES_1080P): (1080, 1920),
            ("1:1", VideoResolution.RES_480P): (480, 480),
            ("1:1", VideoResolution.RES_720P): (720, 720),
            ("1:1", VideoResolution.RES_1080P): (1080, 1080),
        }
    )
)
"""Width and height, all even (libx264 with ``yuv420p`` refuses odd sizes)."""

FINAL_CUT_MAXRATE_BPS: Final[Mapping[VideoResolution, int]] = MappingProxyType(
    {
        VideoResolution.RES_480P: 1_500_000,
        VideoResolution.RES_720P: 3_000_000,
        VideoResolution.RES_1080P: 5_000_000,
    }
)

_RESOLUTIONS_ASCENDING: Final = (
    VideoResolution.RES_480P,
    VideoResolution.RES_720P,
    VideoResolution.RES_1080P,
)


def frame_at(t_ms: int) -> int:
    """The frame of the 30 fps grid at ``t_ms``, rounding half up."""
    return (t_ms * FINAL_CUT_FPS + 500) // 1000


@dataclass(frozen=True, slots=True)
class CutShot:
    """One entry of a cut's plan: which take output covers which span of the song."""

    shot_id: UUID
    take_id: UUID
    output_id: UUID
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class Segment:
    """A plan entry and the exact number of frames it becomes."""

    shot: CutShot
    frames: int


@dataclass(frozen=True, slots=True)
class ShotProblem:
    """One shot that keeps a storyboard from being cut, and why."""

    shot_id: UUID
    reason: StudioFinalCutShotReason


def plan_segments(shots: Sequence[CutShot], duration_ms: int) -> tuple[Segment, ...]:
    """The frame plan of a cut: ``frame_at(end) - frame_at(start)`` frames per shot.

    Raises:
        ValueError: The shots are not contiguous from ``0`` to ``duration_ms``. A complete
            storyboard guarantees they are, so this is a broken plan, not a user error.
    """
    end_ms = 0
    for shot in shots:
        if shot.start_ms != end_ms or shot.end_ms <= shot.start_ms:
            raise ValueError("final cut shots are not contiguous from the start of the song")
        end_ms = shot.end_ms
    if not shots or end_ms != duration_ms:
        raise ValueError("final cut shots do not end at the end of the song")
    return tuple(
        Segment(shot=shot, frames=frame_at(shot.end_ms) - frame_at(shot.start_ms)) for shot in shots
    )


def default_resolution(resolutions: Iterable[str]) -> VideoResolution:
    """The lowest of the picked takes' resolutions (nothing is upscaled unasked).

    Raises:
        ValueError: ``resolutions`` is empty or holds an unknown value.
    """
    return min((VideoResolution(value) for value in resolutions), key=_RESOLUTIONS_ASCENDING.index)


def estimated_max_bytes(duration_ms: int, resolution: VideoResolution) -> int:
    """``ceil(seconds * (maxrate + audio bitrate) / 8)``: the most the file may take."""
    bits_per_second = FINAL_CUT_MAXRATE_BPS[resolution] + FINAL_CUT_AUDIO_BPS
    return -(-duration_ms * bits_per_second // 8000)


def plan_to_json(plan: Sequence[CutShot]) -> list[dict[str, Any]]:
    """The plan as the row stores it (``studio_final_cuts.plan``)."""
    return [
        {
            "shot_id": str(shot.shot_id),
            "take_id": str(shot.take_id),
            "output_id": str(shot.output_id),
            "start_ms": shot.start_ms,
            "end_ms": shot.end_ms,
        }
        for shot in plan
    ]


def plan_from_json(entries: Sequence[Mapping[str, Any]]) -> tuple[CutShot, ...]:
    """A stored plan read back.

    Raises:
        KeyError: An entry lacks a field.
        ValueError: An id is not a UUID.
    """
    return tuple(
        CutShot(
            shot_id=UUID(entry["shot_id"]),
            take_id=UUID(entry["take_id"]),
            output_id=UUID(entry["output_id"]),
            start_ms=int(entry["start_ms"]),
            end_ms=int(entry["end_ms"]),
        )
        for entry in entries
    )


def plan_hash(*, audio_upload_id: UUID, width: int, height: int, plan: Sequence[CutShot]) -> str:
    """``sha256`` of the canonical JSON of everything that decides the cut's bytes."""
    payload = {
        "audio_upload_id": str(audio_upload_id),
        "width": width,
        "height": height,
        "fps": FINAL_CUT_FPS,
        "encoder_version": FINAL_CUT_ENCODER_VERSION,
        "plan": plan_to_json(plan),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def readiness(
    storyboard: StoryboardDocument,
    picks_by_shot: Mapping[UUID, UUID],
    rows_by_take: Mapping[UUID, TakeView],
) -> tuple[ShotProblem, ...]:
    """Every shot, in document order, whose pick cannot stand for it (empty: all of them can).

    A pick stands for its shot when its take is usable for **this** storyboard version
    (:func:`~src.studio.takes.take_usable`): a shot edited or lengthened since the take was
    rendered is ``pick_out_of_date``; a take whose video is gone is ``take_unavailable``.

    Args:
        storyboard: The storyboard version to cut.
        picks_by_shot: ``{shot_id: take_id}`` of the audio version's picks.
        rows_by_take: The facts of each picked take.
    """
    problems: list[ShotProblem] = []
    for scene, shot in iter_shots(storyboard):
        take_id = picks_by_shot.get(shot.id)
        if take_id is None:
            problems.append(ShotProblem(shot.id, StudioFinalCutShotReason.NO_PICK))
            continue
        take = rows_by_take.get(take_id)
        if take is None:
            problems.append(ShotProblem(shot.id, StudioFinalCutShotReason.TAKE_UNAVAILABLE))
            continue
        fingerprint = shot_fingerprint(storyboard, scene, shot)
        if take_usable(take, shot, fingerprint):
            continue
        outdated = (
            take.fingerprint != fingerprint or take.duration_s * 1000 < shot.end_ms - shot.start_ms
        )
        reason = (
            StudioFinalCutShotReason.PICK_OUT_OF_DATE
            if outdated
            else StudioFinalCutShotReason.TAKE_UNAVAILABLE
        )
        problems.append(ShotProblem(shot.id, reason))
    return tuple(problems)
