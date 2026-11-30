"""Storyboard document v1 and its pure normalization and validation."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import UUID

import msgspec
from msgspec import Meta, Struct
from msgspec.structs import replace

from src.studio.constraints import (
    STORYBOARD_MAX_BYTES,
    STORYBOARD_MAX_SHOTS,
    STORYBOARD_SHOT_MAX_MS,
    STORYBOARD_SHOT_MIN_MS,
    collect_count_issues,
    collect_text_issues,
)
from src.studio.errors import (
    CastLookNotFound,
    CastMemberNotFound,
    DocumentIssue,
    StudioDocumentSchemaError,
)
from src.studio.validation import normalize_block, normalize_text

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Mapping

    from src.studio.documents import PlanDocument

STORYBOARD_SCHEMA_VERSION = 1
type AspectRatio = Literal["16:9", "9:16", "1:1"]
type CastLookup = Mapping[UUID, Collection[UUID]]


class ShotCast(Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    cast_member_id: UUID
    look_id: UUID | None = None


class Shot(Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    id: UUID
    start_ms: Annotated[int, Meta(ge=0)]
    end_ms: Annotated[int, Meta(ge=1)]
    description: Annotated[str, Meta(min_length=1, max_length=1500)]
    camera: Annotated[str, Meta(max_length=200)] | None = None
    cast: Annotated[tuple[ShotCast, ...], Meta(max_length=3)] = ()
    render: Literal["references"] = "references"


class Scene(Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    id: UUID
    title: Annotated[str, Meta(min_length=1, max_length=120)]
    setting: Annotated[str, Meta(max_length=600)] | None = None
    section_id: UUID | None = None
    shots: Annotated[tuple[Shot, ...], Meta(min_length=1, max_length=40)]


class StoryboardDocument(Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    aspect_ratio: AspectRatio
    style: Annotated[str, Meta(max_length=600)] | None = None
    scenes: Annotated[tuple[Scene, ...], Meta(min_length=1, max_length=48)]


def normalize_storyboard(document: StoryboardDocument) -> StoryboardDocument:
    return replace(
        document,
        style=normalize_block(document.style),
        scenes=tuple(
            replace(
                scene,
                title=normalize_text(scene.title),
                setting=normalize_block(scene.setting),
                shots=tuple(
                    replace(
                        shot,
                        description=normalize_block(shot.description) or "",
                        camera=normalize_text(shot.camera) or None
                        if shot.camera is not None
                        else None,
                    )
                    for shot in scene.shots
                ),
            )
            for scene in document.scenes
        ),
    )


def storyboard_hash(document: StoryboardDocument, timeline_id: UUID) -> str:
    """A new timeline changes what the storyboard was cut to, even when its shots match."""
    return hashlib.sha256(
        b"storyboard\n" + timeline_id.bytes + msgspec.json.encode(document)
    ).hexdigest()


def decode_stored_storyboard(
    schema_version: int, content: Mapping[str, object]
) -> StoryboardDocument:
    if schema_version != STORYBOARD_SCHEMA_VERSION:
        raise StudioDocumentSchemaError("unsupported storyboard schema version")
    return msgspec.json.decode(msgspec.json.encode(content), type=StoryboardDocument)


def _cast_issues(shot: Shot, path: str, cast_lookup: CastLookup) -> Iterator[DocumentIssue]:
    seen: set[UUID] = set()
    for index, item in enumerate(shot.cast):
        member_path = f"{path}.cast[{index}]"
        if item.cast_member_id in seen:
            yield DocumentIssue(f"{member_path}.cast_member_id", "duplicate_cast")
        seen.add(item.cast_member_id)
        looks = cast_lookup.get(item.cast_member_id)
        if looks is None:
            yield DocumentIssue(f"{member_path}.cast_member_id", CastMemberNotFound.code)
        elif item.look_id is not None and item.look_id not in looks:
            yield DocumentIssue(f"{member_path}.look_id", CastLookNotFound.code)


def without_missing_cast(
    document: StoryboardDocument, cast_lookup: CastLookup
) -> tuple[StoryboardDocument, int, int]:
    """``document`` without its references to cast that no longer exists.

    A shot loses a member that is not in ``cast_lookup``. It keeps a member whose look is no longer
    theirs, without the look. Nothing else changes, so the shots cover what they covered.

    Returns:
        The document, how many distinct members were removed, and how many distinct looks were
        cleared. A removed member's looks are not counted.
    """
    removed_members: set[UUID] = set()
    cleared_looks: set[UUID] = set()

    def kept(cast: tuple[ShotCast, ...]) -> Iterator[ShotCast]:
        for item in cast:
            looks = cast_lookup.get(item.cast_member_id)
            if looks is None:
                removed_members.add(item.cast_member_id)
            elif item.look_id is not None and item.look_id not in looks:
                cleared_looks.add(item.look_id)
                yield replace(item, look_id=None)
            else:
                yield item

    scenes = tuple(
        replace(
            scene,
            shots=tuple(replace(shot, cast=tuple(kept(shot.cast))) for shot in scene.shots),
        )
        for scene in document.scenes
    )
    return replace(document, scenes=scenes), len(removed_members), len(cleared_looks)


def shot_duration_issue(length_ms: int) -> str | None:
    if length_ms < STORYBOARD_SHOT_MIN_MS:
        return "shot_too_short"
    if length_ms > STORYBOARD_SHOT_MAX_MS:
        return "shot_too_long"
    return None


def _shot_issues(
    shot: Shot, path: str, duration_ms: int, previous_start: int, furthest_end: int
) -> Iterator[DocumentIssue]:
    if not 0 <= shot.start_ms < shot.end_ms <= duration_ms:
        yield DocumentIssue(path, "shot_out_of_range")
    if code := shot_duration_issue(shot.end_ms - shot.start_ms):
        yield DocumentIssue(path, code)
    if shot.start_ms < previous_start:
        yield DocumentIssue(f"{path}.start_ms", "shot_order")
    if shot.start_ms < furthest_end:
        yield DocumentIssue(f"{path}.start_ms", "shot_overlap")
    if not shot.description:
        yield DocumentIssue(f"{path}.description", "empty_after_normalization")


def validate_storyboard(
    document: StoryboardDocument, *, duration_ms: int, plan: PlanDocument, cast_lookup: CastLookup
) -> list[DocumentIssue]:
    """Collect issues in a normalized document, including references resolved by the caller."""
    issues: list[DocumentIssue] = []
    collect_text_issues(document, issues)
    collect_count_issues(document, issues)
    if not document.scenes:
        issues.append(DocumentIssue("scenes", "too_few_items"))
    if len(msgspec.json.encode(document)) > STORYBOARD_MAX_BYTES:
        issues.append(DocumentIssue("", "document_too_large"))
    if sum(len(scene.shots) for scene in document.scenes) > STORYBOARD_MAX_SHOTS:
        issues.append(DocumentIssue("scenes", "too_many_shots"))

    sections = {section.id for section in plan.sections}
    ids: set[UUID] = set()
    previous_start, furthest_end = -1, -1
    for scene_index, scene in enumerate(document.scenes):
        scene_path = f"scenes[{scene_index}]"
        if scene.id in ids:
            issues.append(DocumentIssue(f"{scene_path}.id", "duplicate_id"))
        ids.add(scene.id)
        if not scene.title:
            issues.append(DocumentIssue(f"{scene_path}.title", "empty_after_normalization"))
        if scene.section_id is not None and scene.section_id not in sections:
            issues.append(DocumentIssue(f"{scene_path}.section_id", "unknown_section"))
        if not scene.shots:
            issues.append(DocumentIssue(f"{scene_path}.shots", "too_few_items"))
        for shot_index, shot in enumerate(scene.shots):
            path = f"{scene_path}.shots[{shot_index}]"
            if shot.id in ids:
                issues.append(DocumentIssue(f"{path}.id", "duplicate_id"))
            ids.add(shot.id)
            issues.extend(_shot_issues(shot, path, duration_ms, previous_start, furthest_end))
            issues.extend(_cast_issues(shot, path, cast_lookup))
            previous_start, furthest_end = shot.start_ms, max(furthest_end, shot.end_ms)
    return issues


def is_complete(document: StoryboardDocument, *, duration_ms: int) -> bool:
    """Whether the shots cover the entire audio with no gaps."""
    end_ms = 0
    for scene in document.scenes:
        for shot in scene.shots:
            if shot.start_ms != end_ms or shot.end_ms <= shot.start_ms:
                return False
            end_ms = shot.end_ms
    return end_ms > 0 and end_ms == duration_ms
