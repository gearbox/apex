"""The shot-prompt run: its request, its prompt and its graph against a scripted model (S4b-11)."""

# ruff: noqa: RUF001 - the template's range dash is an en dash on purpose

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import msgspec
import pytest
from msgspec.structs import replace

from src.core.enums import StudioRunKind
from src.core.enums import StudioRunStage as Stage
from src.llm.port import LlmOutputInvalid
from src.studio.director.context import ShotCastLine, ShotLyricLine, ShotPromptSnapshot
from src.studio.director.drafts import ShotPromptDraft
from src.studio.director.prompts.shot_prompt_v1 import MAX_PROMPT_CHARS, build_messages
from src.studio.errors import DocumentIssue, StudioDocumentInvalid
from src.studio.planner.drafts import DraftRefusal
from src.studio.planner.errors import PlannerStateError
from src.studio.planner.graphs.shot_prompt import (
    MAX_LLM_CALLS,
    ShotPromptDeps,
    compile_shot_prompt_graph,
    run_shot_prompt_graph,
)
from src.studio.planner.outcome import RunRefused, RunRejected, ShotPromptReady
from src.studio.run_failures import ERR_SHOT_PROMPT_INVALID, failure_of_outcome
from src.studio.run_requests import (
    RunRequest,
    ShotPromptRunInputs,
    ShotPromptRunRequest,
    normalize_run_request,
)
from tests.llm_support import FakeLlm
from tests.unit.studio.test_plan_graph import CONTEXT as BASE_CONTEXT

if TYPE_CHECKING:
    from src.studio.planner.context import RunContextSnapshot

pytestmark = pytest.mark.unit

GRAPH = compile_shot_prompt_graph()
TEMPLATE = "Style: Soft 35mm film\nMira walks.\nImage 1–3 are Mira: Tall, red coat."


def _snapshot(**changes: object) -> ShotPromptSnapshot:
    base = ShotPromptSnapshot(
        storyboard_id=UUID(int=1),
        shot_id=UUID(int=2),
        aspect_ratio="16:9",
        style="Soft 35mm film",
        scene_title="Harbour",
        setting="A grey harbour.",
        description="Mira walks along the quay.",
        camera="Slow push-in",
        start_ms=0,
        end_ms=4_000,
        cast=(
            ShotCastLine(
                name="Mira", appearance="Tall, red coat.", look="Rain coat", images="Image 1–3"
            ),
        ),
        lyrics=(ShotLyricLine(text="Lanterns on the water", start_ms=1_000, end_ms=3_000),),
        template=TEMPLATE,
        current=None,
        instruction=None,
    )
    return replace(base, **changes)


def _context(**changes: object) -> RunContextSnapshot:
    return replace(BASE_CONTEXT, shot_prompt=_snapshot(**changes))


async def _run(llm: FakeLlm, context: RunContextSnapshot | None = None):  # type: ignore[no-untyped-def]
    stages: list[Stage] = []

    async def on_stage(stage: Stage) -> None:
        stages.append(stage)

    outcome = await run_shot_prompt_graph(
        GRAPH, context or _context(), ShotPromptDeps(llm, on_stage)
    )
    return outcome, stages


def _draft(prompt: str, *, refusal: str | None = None) -> ShotPromptDraft:
    return ShotPromptDraft(refusal=refusal, prompt=prompt)


# -- the request -------------------------------------------------------------------------------------


def test_the_request_decodes_from_its_tagged_union_and_carries_no_memories() -> None:
    body = {"kind": "shot_prompt", "storyboard_id": str(uuid4()), "shot_id": str(uuid4())}
    request = msgspec.convert(body, RunRequest)
    assert isinstance(request, ShotPromptRunRequest)
    assert request.memory_ids == ()
    assert request.auto_fill is False
    assert (request.instruction, request.current_prompt) == (None, None)


@pytest.mark.parametrize("extra", ["memory_ids", "auto_fill", "cast_member_ids"])
def test_a_client_cannot_send_what_the_kind_does_not_take(extra: str) -> None:
    body = {"kind": "shot_prompt", "storyboard_id": str(uuid4()), "shot_id": str(uuid4())}
    with pytest.raises(msgspec.ValidationError):
        msgspec.convert({**body, extra: []}, RunRequest)


@pytest.mark.parametrize(
    "field", [{"instruction": "x" * 501}, {"current_prompt": ""}, {"current_prompt": "x" * 4097}]
)
def test_the_wire_limits_hold(field: dict[str, str]) -> None:
    body = {"kind": "shot_prompt", "storyboard_id": str(uuid4()), "shot_id": str(uuid4())}
    with pytest.raises(msgspec.ValidationError):
        msgspec.convert({**body, **field}, RunRequest)


def test_text_is_normalized_and_a_blank_instruction_is_none() -> None:
    request = ShotPromptRunRequest(
        storyboard_id=uuid4(),
        shot_id=uuid4(),
        instruction="   ",
        current_prompt="  Café at night\r\n ",
    )
    normalized = normalize_run_request(request)
    assert normalized.instruction is None
    assert normalized.current_prompt == "Café at night"


def test_a_blank_current_prompt_is_refused_after_normalization() -> None:
    request = ShotPromptRunRequest(storyboard_id=uuid4(), shot_id=uuid4(), current_prompt="  \n ")
    with pytest.raises(StudioDocumentInvalid) as raised:
        normalize_run_request(request)
    assert [(i.path, i.code) for i in raised.value.issues] == [
        ("current_prompt", "empty_after_normalization")
    ]


def test_the_request_hash_input_is_the_request_as_sent() -> None:
    first = ShotPromptRunRequest(storyboard_id=UUID(int=1), shot_id=UUID(int=2))
    encoded = msgspec.json.encode(first)
    assert b"shot_prompt" in encoded
    assert b"memory_ids" not in encoded  # a class variable is no field


def test_the_inputs_are_ids_only() -> None:
    inputs = ShotPromptRunInputs(
        storyboard_id=UUID(int=1), shot_id=UUID(int=2), audio_version_id=UUID(int=3)
    )
    assert set(msgspec.to_builtins(inputs)) == {"storyboard_id", "shot_id", "audio_version_id"}


# -- the prompt --------------------------------------------------------------------------------------


def test_the_prompt_shows_the_shot_the_cast_the_lyrics_and_the_base_prompt() -> None:
    system, user = build_messages(_context(instruction="Make it rainy."))
    assert system.role == "system"
    assert str(MAX_PROMPT_CHARS) in system.content
    assert "exactly as written" in system.content
    assert 'or several, like "Image 1 and Image 3"' in system.content
    for needle in (
        "Soft 35mm film",
        "Harbour",
        "A grey harbour.",
        "Mira walks along the quay.",
        "Slow push-in",
        "Mira (Image 1–3)",
        "appearance: Tall, red coat.",
        "look: Rain coat",
        "Lanterns on the water",
        "duration: 4.0s",
        "Make it rainy.",
        TEMPLATE,
    ):
        assert needle in user.content, needle
    assert "<instruction>" in user.content


def test_a_prompt_the_user_edited_replaces_the_template_as_the_base() -> None:
    _, user = build_messages(_context(current="MY OWN WORDING, Image 1–3 is Mira"))
    assert "MY OWN WORDING" in user.content
    assert TEMPLATE not in user.content


def test_a_shot_without_cast_or_lyrics_says_so() -> None:
    _, user = build_messages(_context(cast=(), lyrics=(), style=None, setting=None, camera=None))
    assert "No cast in this shot." in user.content
    assert "No lyric lines in this shot." in user.content
    assert "No style given." in user.content
    assert "<instruction>" not in user.content


def test_the_prompt_never_shows_ids() -> None:
    _, user = build_messages(_context())
    assert str(UUID(int=1)) not in user.content
    assert str(UUID(int=2)) not in user.content


def test_without_a_snapshot_the_prompt_cannot_be_built() -> None:
    with pytest.raises(RuntimeError):
        build_messages(BASE_CONTEXT)


# -- the graph ---------------------------------------------------------------------------------------


async def test_a_good_rewrite_is_accepted_in_one_call() -> None:
    llm = FakeLlm(_draft("  Mira walks the quay as Image 1-3, rain on the lanterns.  "))

    outcome, stages = await _run(llm)

    assert outcome == ShotPromptReady("Mira walks the quay as Image 1-3, rain on the lanterns.")
    assert llm.call_count == 1
    assert stages == [Stage.DRAFTING, Stage.VALIDATING]


async def test_a_rewrite_that_drops_an_image_name_is_asked_again_and_the_revision_may_pass() -> (
    None
):
    llm = FakeLlm(_draft("Mira walks the quay."), _draft("Image 1–3 are Mira, walking the quay."))

    outcome, stages = await _run(llm)

    assert outcome == ShotPromptReady("Image 1–3 are Mira, walking the quay.")
    assert llm.call_count == 2
    assert stages == [Stage.DRAFTING, Stage.VALIDATING, Stage.REVISING, Stage.VALIDATING]
    feedback = llm.calls[1][-1].content
    assert "image_marker_missing" in feedback
    assert "Image 1-3" in feedback  # the dropped name is told to the model
    assert "Mira walks the quay." in llm.calls[1][-2].content  # its own draft is echoed back


async def test_two_rewrites_that_drop_the_name_fail_the_run_shot_prompt_invalid() -> None:
    llm = FakeLlm(_draft("Mira walks."), _draft("Mira walks again."))

    outcome, _ = await _run(llm)

    assert isinstance(outcome, RunRejected)
    assert outcome.kind is StudioRunKind.SHOT_PROMPT
    assert outcome.issues == (DocumentIssue("prompt", "image_marker_missing"),)
    failure = failure_of_outcome(outcome)
    assert failure.code == ERR_SHOT_PROMPT_INVALID == "shot_prompt_invalid"
    assert failure.detail == {"issues": [{"path": "prompt", "code": "image_marker_missing"}]}
    assert llm.call_count == MAX_LLM_CALLS == 2


async def test_a_base_prompt_without_image_names_requires_none() -> None:
    llm = FakeLlm(_draft("Mira walks along the quay."))
    outcome, _ = await _run(llm, _context(template="Mira walks.", cast=()))
    assert outcome == ShotPromptReady("Mira walks along the quay.")


async def test_the_users_edited_prompt_decides_which_names_must_survive() -> None:
    context = _context(current="Image 4 is Jo, in the rain.", template=TEMPLATE)
    llm = FakeLlm(
        _draft("Image 1–3 are Mira, but Jo is gone."), _draft("Jo (Image 4) stands in the rain.")
    )
    outcome, _ = await _run(llm, context)
    assert outcome == ShotPromptReady("Jo (Image 4) stands in the rain.")


@pytest.mark.parametrize(
    ("prompt", "code"),
    [
        ("   ", "empty_after_normalization"),
        ("Image 1–3 " + "x" * MAX_PROMPT_CHARS, "too_long"),
        ("Image 1–3 \x00 hidden", "invalid_character"),
    ],
)
async def test_an_unusable_prompt_is_revised_once_then_rejected(prompt: str, code: str) -> None:
    llm = FakeLlm(_draft(prompt), _draft(prompt))
    outcome, _ = await _run(llm)
    assert isinstance(outcome, RunRejected)
    assert code in {issue.code for issue in outcome.issues}
    assert llm.call_count == 2


async def test_the_length_limit_is_checked_after_normalization() -> None:
    exactly = "Image 1–3 " + "x" * (MAX_PROMPT_CHARS - len("Image 1–3 "))
    outcome, _ = await _run(FakeLlm(_draft(f"  {exactly}  ")))
    assert outcome == ShotPromptReady(exactly)


async def test_a_refusal_ends_the_run_at_once() -> None:
    llm = FakeLlm(_draft("", refusal="content_policy"))
    outcome, _ = await _run(llm)
    assert outcome == RunRefused(DraftRefusal.CONTENT_POLICY)
    assert llm.call_count == 1


async def test_an_undecodable_reply_is_asked_again_within_the_two_calls() -> None:
    llm = FakeLlm(LlmOutputInvalid("garbled"), _draft("Image 1–3 are Mira."))
    outcome, _ = await _run(llm)
    assert outcome == ShotPromptReady("Image 1–3 are Mira.")
    assert llm.call_count == 2


async def test_two_undecodable_replies_fail_the_run_shot_prompt_invalid() -> None:
    llm = FakeLlm(LlmOutputInvalid("garbled"), LlmOutputInvalid("garbled"))
    outcome, _ = await _run(llm)
    assert isinstance(outcome, RunRejected)
    assert outcome.issues == (DocumentIssue("", "invalid_draft"),)
    assert llm.call_count == 2


async def test_a_run_without_a_snapshot_is_a_planner_state_error() -> None:
    with pytest.raises(RuntimeError):
        await _run(FakeLlm(_draft("x")), BASE_CONTEXT)


async def test_a_validating_node_reached_without_a_snapshot_raises_a_named_error() -> None:
    from src.studio.planner.graphs import shot_prompt as module

    state = module.ShotPromptState(
        context=BASE_CONTEXT,
        messages=(),
        draft=_draft("x"),
        issues=(),
        missing=frozenset(),
        revisions=0,
        llm_calls=1,
        outcome=None,
    )

    class _Runtime:
        context = ShotPromptDeps(FakeLlm(), lambda _stage: _noop())

    async def _noop() -> None:
        return None

    with pytest.raises(PlannerStateError):
        await module._validate(state, _Runtime())  # type: ignore[arg-type]
