"""The pure core of shot takes (S4b): what a take is rendered from, and when one can be reused.

No I/O and no ``src.api`` / ``src.db`` / ``src.integrations`` import: a storyboard document and the
cast's render facts go in, and a hash, a reference plan, a template, a duration or a yes/no
comes out. The services that read the database and call the generation pipeline build on it.

The one rule that shapes everything else here (S4b-1, S4b-7): a take belongs to an audio version
and a shot id, and records the **fingerprint** of what the storyboard said about the shot's picture
- the style and aspect ratio, the scene's setting, the shot's description, camera and cast. Any
storyboard version whose shot has the same id and fingerprint can use the take. The fingerprint
leaves out the times of the shot (the clip's length is checked separately), the resolution, the
cast's reference images (mutable rows; an old take still shows the look it was made with) and the
text the take actually sent (the user's choice, which must not orphan its own take).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final
from uuid import UUID  # noqa: TC003 - runtime: dataclass annotations

from src.studio.constraints import TAKE_MAX_REFERENCES
from src.studio.validation import normalize_block

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from src.studio.storyboard import Scene, Shot, StoryboardDocument

__all__ = [
    "CastRenderInfo",
    "ReferencePlan",
    "ShotRenderPlan",
    "TakeView",
    "compose_shot_prompt",
    "find_shot",
    "image_markers",
    "image_name",
    "iter_shots",
    "missing_image_markers",
    "pick_references",
    "plan_shot",
    "shot_fingerprint",
    "take_duration_s",
    "take_usable",
]

_EN_DASH: Final = "\N{EN DASH}"
_DASHES: Final = str.maketrans({_EN_DASH: "-", "\N{EM DASH}": "-", "\N{MINUS SIGN}": "-"})
_IMAGE_MARKER: Final = re.compile(r"\bImage\s+(\d{1,2})(?:\s*-\s*(\d{1,2}))?", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class CastRenderInfo:
    """What a take needs to know of one cast member (read by the service, never by this module).

    ``reference_ids`` are the member's reference images in their stored order; each look names a
    subset of them (``look_reference_ids``, also in the stored order).
    """

    name: str
    appearance: str | None
    reference_ids: tuple[UUID, ...]
    look_reference_ids: Mapping[UUID, tuple[UUID, ...]]


@dataclass(frozen=True, slots=True)
class ReferencePlan:
    """The references one cast member of a shot contributes, and the image numbers they take."""

    member_id: UUID
    name: str
    appearance: str | None
    reference_ids: tuple[UUID, ...]
    first_image: int | None
    """The 1-based number of the member's first reference in the prompt, ``None`` without any."""

    @property
    def last_image(self) -> int | None:
        """The number of the member's last reference."""
        if self.first_image is None:
            return None
        return self.first_image + len(self.reference_ids) - 1


@dataclass(frozen=True, slots=True)
class ShotRenderPlan:
    """Everything a take is built from, derived from a shot and its cast."""

    shot_id: UUID
    fingerprint: str
    mode: str
    """``"r2v"`` when the plan has references, else ``"t2v"``."""
    references: tuple[ReferencePlan, ...]
    reference_ids: tuple[UUID, ...]
    """Every reference, in the order the prompt numbers them."""
    duration_s: int
    prompt: str
    """The server's template prompt for the shot."""


@dataclass(frozen=True, slots=True)
class TakeView:
    """The facts of a take that decide whether it can be reused (read through its job)."""

    shot_id: UUID
    fingerprint: str
    duration_s: int
    job_completed: bool
    has_output: bool
    expired: bool


def iter_shots(storyboard: StoryboardDocument) -> Iterator[tuple[Scene, Shot]]:
    """Every shot with its scene, in document order."""
    for scene in storyboard.scenes:
        for shot in scene.shots:
            yield scene, shot


def find_shot(storyboard: StoryboardDocument, shot_id: UUID) -> tuple[Scene, Shot] | None:
    """The shot with this id and its scene, or ``None``."""
    for scene, shot in iter_shots(storyboard):
        if shot.id == shot_id:
            return scene, shot
    return None


def shot_fingerprint(storyboard: StoryboardDocument, scene: Scene, shot: Shot) -> str:
    """The identity of what ``shot`` shows: ``sha256`` of the canonical JSON (S4b-7).

    Covers the storyboard's style and aspect ratio, the scene's setting, and the shot's
    description, camera and cast (member and look ids, in order). It does **not** cover timing,
    resolution, or the cast's reference images. The text a take sent is the user's own choice and
    is not part of it either, or an edited take would orphan itself.
    """
    # The prompt a take sent is NOT part of its fingerprint: an edited prompt would orphan its own take.
    payload = {
        "style": storyboard.style,
        "aspect_ratio": storyboard.aspect_ratio,
        "setting": scene.setting,
        "description": shot.description,
        "camera": shot.camera,
        "cast": [
            [str(item.cast_member_id), str(item.look_id) if item.look_id is not None else None]
            for item in shot.cast
        ],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def take_duration_s(shot: Shot, *, model_min: int, model_max: int) -> int:
    """Whole seconds to render: the shot's length rounded **up**, within the model's limits (S4b-10).

    A shot shorter than the model's minimum renders the minimum (a later assembly trims it).
    """
    seconds = math.ceil((shot.end_ms - shot.start_ms) / 1000)
    return max(model_min, min(model_max, seconds))


def _shares(members: int, slots: int) -> list[int]:
    """``slots`` split fairly over ``members``: ``slots // members`` each, the rest to the earliest."""
    base, extra = divmod(slots, members)
    return [base + (1 if index < extra else 0) for index in range(members)]


def pick_references(shot: Shot, cast: Mapping[UUID, CastRenderInfo]) -> tuple[ReferencePlan, ...]:
    """Choose the reference images of a shot, one plan per cast member, in the shot's order (S4b-9).

    A member contributes the references of the look the shot names, else all of their own, in
    their stored order (a look without references contributes none). The model takes at most
    :data:`~src.studio.constraints.TAKE_MAX_REFERENCES` images, so the slots are shared fairly
    among the members **that have references**: each of ``k`` of them gets ``8 // k``, and the
    remainder goes to the earliest. A member who has fewer than their share leaves the rest
    unused. Images are numbered from 1 across the plans, in order.

    Raises:
        KeyError: A cast member of the shot is missing from ``cast`` (the service checks first).
    """
    candidates: list[tuple[UUID, CastRenderInfo, tuple[UUID, ...]]] = []
    for item in shot.cast:
        info = cast[item.cast_member_id]
        chosen = (
            info.look_reference_ids.get(item.look_id, ())
            if item.look_id is not None
            else info.reference_ids
        )
        candidates.append((item.cast_member_id, info, chosen))
    with_references = sum(1 for _, _, chosen in candidates if chosen)
    shares = _shares(with_references, TAKE_MAX_REFERENCES) if with_references else []
    plans: list[ReferencePlan] = []
    next_image = 1
    rank = 0
    for member_id, info, chosen in candidates:
        taken: tuple[UUID, ...] = ()
        first_image: int | None = None
        if chosen:
            taken = chosen[: shares[rank]]
            rank += 1
            first_image = next_image
            next_image += len(taken)
        plans.append(
            ReferencePlan(
                member_id=member_id,
                name=info.name,
                appearance=info.appearance,
                reference_ids=taken,
                first_image=first_image,
            )
        )
    return tuple(plans)


def image_name(plan: ReferencePlan) -> str | None:
    """The name the template gives the plan's images: ``Image 4`` or ``Image 1-3`` (``None``
    without references). The one spelling of it: the template, the rewrite's context and the
    checks all read the images by this name."""
    if plan.first_image is None:
        return None
    last = plan.last_image
    if last == plan.first_image:
        return f"Image {plan.first_image}"
    return f"Image {plan.first_image}{_EN_DASH}{last}"


def _cast_line(plan: ReferencePlan) -> str | None:
    appearance = plan.appearance.strip() if plan.appearance else ""
    name = image_name(plan)
    if name is None:
        return f"{plan.name}: {appearance}" if appearance else None
    verb = "is" if plan.last_image == plan.first_image else "are"
    return f"{name} {verb} {plan.name}" + (f": {appearance}" if appearance else "")


def compose_shot_prompt(
    storyboard: StoryboardDocument,
    scene: Scene,
    shot: Shot,
    references: Sequence[ReferencePlan],
) -> str:
    """The server's template prompt for a shot, deterministic and normalized (S4b-2).

    In this order, with empty parts left out: ``Style: …``, ``Setting: …``, the shot description,
    ``Camera: …``, then one line per cast member (``Image 1-3 are <name>: <appearance>``, or
    ``<name>: <appearance>`` for a member without references). The caller refuses a result longer
    than the take limit; this function never truncates.
    """
    parts: list[str] = []
    if storyboard.style:
        parts.append(f"Style: {storyboard.style}")
    if scene.setting:
        parts.append(f"Setting: {scene.setting}")
    parts.append(shot.description)
    if shot.camera:
        parts.append(f"Camera: {shot.camera}")
    parts.extend(line for plan in references if (line := _cast_line(plan)) is not None)
    return normalize_block("\n".join(parts)) or ""


def plan_shot(
    storyboard: StoryboardDocument,
    scene: Scene,
    shot: Shot,
    cast: Mapping[UUID, CastRenderInfo],
    *,
    model_min: int,
    model_max: int,
) -> ShotRenderPlan:
    """Derive everything a take of ``shot`` is built from.

    Raises:
        KeyError: A cast member of the shot is missing from ``cast`` (the service checks first).
    """
    references = pick_references(shot, cast)
    reference_ids = tuple(ref for plan in references for ref in plan.reference_ids)
    return ShotRenderPlan(
        shot_id=shot.id,
        fingerprint=shot_fingerprint(storyboard, scene, shot),
        mode="r2v" if reference_ids else "t2v",
        references=references,
        reference_ids=reference_ids,
        duration_s=take_duration_s(shot, model_min=model_min, model_max=model_max),
        prompt=compose_shot_prompt(storyboard, scene, shot, references),
    )


def take_usable(take: TakeView, shot: Shot, fingerprint: str) -> bool:
    """Whether ``take`` can stand for ``shot`` of a storyboard whose shot has ``fingerprint`` (S4b-1).

    The shot id and the fingerprint match, the job completed with an output that has not expired,
    and the clip is at least as long as the shot (a retimed shot that got longer loses its take;
    one that got shorter keeps it).
    """
    return (
        take.shot_id == shot.id
        and take.fingerprint == fingerprint
        and take.job_completed
        and take.has_output
        and not take.expired
        and take.duration_s * 1000 >= shot.end_ms - shot.start_ms
    )


def image_markers(text: str) -> frozenset[str]:
    """The ``Image N`` / ``Image N-M`` names a text uses, each in one spelling (``Image 1-3``).

    Dashes of every kind read the same, and case and spacing do not matter. The "AI" rewrite must
    keep every marker of its input exactly (S4b-11): the numbers are how the model knows which
    reference is which.
    """
    found: set[str] = set()
    for match in _IMAGE_MARKER.finditer(text.translate(_DASHES)):
        first, last = match.group(1), match.group(2)
        found.add(f"Image {first}-{last}" if last else f"Image {first}")
    return frozenset(found)


def missing_image_markers(source: str, rewritten: str) -> frozenset[str]:
    """The markers of ``source`` that ``rewritten`` does not keep (empty: all of them survive)."""
    return image_markers(source) - image_markers(rewritten)
