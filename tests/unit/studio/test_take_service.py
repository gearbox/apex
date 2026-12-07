"""Service guards for shot take requests (S4b)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from msgspec.structs import replace

from src.api.services.studio_takes.request import StudioTakeService, _Board, _Pick
from src.studio.errors import DocumentIssue, StudioDocumentInvalid
from src.studio.storyboard import Scene, Shot, StoryboardDocument

pytestmark = pytest.mark.unit


async def test_empty_template_prompt_is_a_document_issue() -> None:
    shot = Shot(id=uuid4(), start_ms=0, end_ms=4_000, description="A shot.")
    shot = replace(shot, description=" ")
    scene = Scene(id=uuid4(), title="Shore", shots=(shot,))
    document = StoryboardDocument(aspect_ratio="16:9", scenes=(scene,))
    board = _Board(storyboard_id=uuid4(), audio_id=uuid4(), document=document, duration_ms=4_000)
    service = object.__new__(StudioTakeService)

    with pytest.raises(StudioDocumentInvalid) as raised:
        await service._plans(board, [_Pick(scene, shot, "scenes[0].shots[0]")], uuid4(), "vex")

    assert raised.value.issues == (
        DocumentIssue("scenes[0].shots[0].description", "empty_after_normalization"),
    )
    assert raised.value.status_code == 422
