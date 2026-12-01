"""Turn local keys into a normalized storyboard with server-assigned times and IDs."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import structlog

from src.core.uid import new_id
from src.studio.errors import DocumentIssue, StoryboardInvalid
from src.studio.storyboard import (
    Scene,
    Shot,
    ShotCast,
    StoryboardDocument,
    is_complete,
    normalize_storyboard,
    shot_duration_issue,
    validate_storyboard,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from src.studio.director.context import CastSnapshot
    from src.studio.director.cuts import CutPoint
    from src.studio.director.drafts import CastDraft, SceneDraft, ShotDraft, StoryboardDraft
    from src.studio.documents import PlanDocument
    from src.studio.storyboard import AspectRatio

logger = structlog.get_logger(__name__)
# These can come from free text, list lengths or repeated cast keys in a schema-valid draft.
_DRAFT_ISSUES = frozenset(
    {
        "empty_after_normalization",
        "document_too_large",
        "too_long_after_normalization",
        "invalid_character",
        "too_many_items",
        "too_few_items",
        "too_many_shots",
        "duplicate_cast",
    }
)


def section_keys(plan: PlanDocument) -> dict[str, UUID]:
    return {f"s{index}": section.id for index, section in enumerate(plan.sections, 1)}


@dataclass(slots=True)
class _Mapping:
    cuts: dict[str, int]
    sections: dict[str, UUID]
    members: dict[str, CastSnapshot]
    issues: list[DocumentIssue] = field(default_factory=list)
    start_ms: int = 0

    def cast(self, draft: CastDraft, path: str) -> ShotCast | None:
        member = self.members.get(draft.member)
        if member is None:
            self.issues.append(DocumentIssue(f"{path}.member", "unknown_cast_member"))
            return None
        if draft.look is None:
            return ShotCast(cast_member_id=member.id)
        for look in member.looks:
            if look.key == draft.look:
                return ShotCast(cast_member_id=member.id, look_id=look.id)
        self.issues.append(DocumentIssue(f"{path}.look", "unknown_cast_look"))
        return None

    def shot(self, draft: ShotDraft, path: str) -> Shot | None:
        cast = tuple(
            item
            for index, candidate in enumerate(draft.cast)
            if (item := self.cast(candidate, f"{path}.cast[{index}]")) is not None
        )
        end_ms = self.cuts.get(draft.until)
        if end_ms is None:
            self.issues.append(DocumentIssue(f"{path}.until", "unknown_cut"))
            return None
        if end_ms <= self.start_ms:
            self.issues.append(DocumentIssue(f"{path}.until", "shot_order"))
            return None
        if code := shot_duration_issue(end_ms - self.start_ms):
            self.issues.append(DocumentIssue(f"{path}.until", code))
        shot = Shot(
            id=new_id(),
            start_ms=self.start_ms,
            end_ms=end_ms,
            description=draft.description,
            camera=draft.camera,
            cast=cast,
        )
        self.start_ms = end_ms
        return shot

    def scene(self, draft: SceneDraft, path: str) -> Scene:
        section = self.sections.get(draft.section) if draft.section is not None else None
        if draft.section is not None and section is None:
            self.issues.append(DocumentIssue(f"{path}.section", "unknown_section"))
        shots = tuple(
            shot
            for index, item in enumerate(draft.shots)
            if (shot := self.shot(item, f"{path}.shots[{index}]")) is not None
        )
        return Scene(
            id=new_id(), title=draft.title, setting=draft.setting, section_id=section, shots=shots
        )


def map_draft(
    draft: StoryboardDraft,
    *,
    cuts: Sequence[CutPoint],
    plan: PlanDocument,
    cast: Sequence[CastSnapshot],
    aspect_ratio: AspectRatio,
) -> tuple[StoryboardDocument | None, tuple[DocumentIssue, ...]]:
    if not cuts:
        raise StoryboardInvalid
    mapping = _Mapping(
        {cut.key: cut.t_ms for cut in cuts},
        section_keys(plan),
        {member.key: member for member in cast},
    )
    scenes = tuple(
        mapping.scene(scene, f"scenes[{index}]") for index, scene in enumerate(draft.scenes)
    )
    duration_ms = cuts[-1].t_ms
    if mapping.start_ms != duration_ms:
        mapping.issues.append(DocumentIssue("scenes", "storyboard_incomplete"))
    if mapping.issues:
        return None, tuple(mapping.issues)

    storyboard = normalize_storyboard(
        StoryboardDocument(
            aspect_ratio=aspect_ratio,
            style=draft.style,
            scenes=scenes,
        )
    )
    cast_lookup = {member.id: {look.id for look in member.looks} for member in cast}
    issues = validate_storyboard(
        storyboard, duration_ms=duration_ms, plan=plan, cast_lookup=cast_lookup
    )
    unexpected = {issue.code for issue in issues} - _DRAFT_ISSUES
    if unexpected:
        logger.error("director.mapping_invalid", codes=sorted(unexpected))
        raise StoryboardInvalid
    if issues:
        return None, tuple(issues)
    if not is_complete(storyboard, duration_ms=duration_ms):
        logger.error("director.mapping_invalid", codes=["storyboard_incomplete"])
        raise StoryboardInvalid
    return storyboard, ()
