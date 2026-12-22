"""One handler turns every StudioError into the unified ErrorEnvelope."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

import msgspec
import pytest
from litestar import Litestar, get
from litestar.testing import TestClient
from structlog.testing import capture_logs

from src.api.app import global_exception_handler, studio_error_handler
from src.core.enums import ArtworkIneligibleReason, StudioFinalCutShotReason
from src.studio import errors as e
from src.studio.final_cut import ShotProblem

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.unit

_ISSUES = (e.DocumentIssue("sections[0].label", "reserved_characters"),)

CASES: list[tuple[Callable[[], Exception], int, str]] = [
    (e.StudioNotFound, 404, "not_found"),
    (e.ArtistNotFound, 404, "artist_not_found"),
    (e.ParentVersionNotFound, 404, "parent_version_not_found"),
    (e.PlanVersionNotFound, 404, "plan_version_not_found"),
    (e.InvalidCursor, 400, "invalid_cursor"),
    (lambda: e.ImportInvalid(_ISSUES, {"plan.sections[0].label": 3}), 422, "import_invalid"),
    (lambda: e.StudioDocumentInvalid(_ISSUES), 422, "document_invalid"),
    (e.TrackOrderMismatch, 422, "track_order_mismatch"),
    (e.ArtistNameConflict, 409, "artist_name_conflict"),
    (e.ArtistLimitReached, 409, "artist_limit_reached"),
    (lambda: e.ArtistInUse(3), 409, "artist_in_use"),
    (e.ProjectHasTracks, 409, "project_has_tracks"),
    (e.TrackLimitReached, 409, "track_limit_reached"),
    (e.VersionLimitReached, 409, "version_limit_reached"),
    (e.VersionUnchanged, 409, "version_unchanged"),
    (e.PlanRequired, 409, "plan_required"),
    (e.RealizedPlanRequired, 422, "plan_required"),
    (lambda: e.LyricsIncompatibleWithPlan(_ISSUES), 409, "lyrics_incompatible_with_plan"),
    (e.VersionIsCurrent, 409, "version_is_current"),
    (lambda: e.VersionHasChildren(2), 409, "version_has_children"),
    (lambda: e.VersionIsLyricsBase(1), 409, "version_is_lyrics_base"),
    (e.RunNotFound, 404, "run_not_found"),
    (e.LyricsVersionNotFound, 404, "lyrics_version_not_found"),
    (e.LyricsRequired, 409, "lyrics_required"),
    (e.VersionInUseByRun, 409, "version_in_use_by_run"),
    (e.IdempotencyKeyRequired, 400, "idempotency_key_required"),
    (e.MemoryNotFound, 404, "memory_not_found"),
    (e.MemoryLimitReached, 409, "memory_limit_reached"),
    (e.RunInProgress, 409, "run_in_progress"),
    (e.RunLimitReached, 409, "run_limit_reached"),
    (e.RunNotCancellable, 409, "run_not_cancellable"),
    (e.IdempotencyConflict, 409, "idempotency_conflict"),
    (e.RunRateLimited, 429, "run_rate_limited"),
    (e.ChatNotFound, 404, "chat_not_found"),
    (e.MessageNotFound, 404, "message_not_found"),
    (e.MemoryDraftNotFound, 404, "memory_draft_not_found"),
    (e.ChatLimitReached, 409, "chat_limit_reached"),
    (e.ChatFull, 409, "chat_full"),
    (e.ChatReplyInProgress, 409, "chat_reply_in_progress"),
    (e.ChatBusy, 409, "chat_busy"),
    (e.ArtistBusy, 409, "artist_busy"),
    (e.MemoryDraftInProgress, 409, "memory_draft_in_progress"),
    (e.MessageNotComplete, 422, "message_not_complete"),
    (e.ChatRateLimited, 429, "chat_rate_limited"),
    (e.CastMemberNotFound, 404, "cast_member_not_found"),
    (e.CastReferenceNotFound, 404, "cast_reference_not_found"),
    (e.CastLookNotFound, 404, "cast_look_not_found"),
    (e.AssetNotFound, 404, "asset_not_found"),
    (lambda: e.AssetNotEligible("derivative"), 422, "asset_not_eligible"),
    (
        lambda: e.ArtworkNotEligible(
            ArtworkIneligibleReason.NOT_SQUARE,
            asset="upload:00000000-0000-0000-0000-000000000001",
            width=1000,
            height=999,
            content_type="image/png",
        ),
        422,
        "artwork_not_eligible",
    ),
    (e.InvalidAssetRef, 400, "invalid_asset_ref"),
    (e.InvalidReferenceOrder, 422, "invalid_order"),
    (e.CastNameTaken, 409, "cast_name_taken"),
    (e.CastLabelTaken, 409, "cast_label_taken"),
    (e.CastLookNameTaken, 409, "cast_look_name_taken"),
    (lambda: e.CastLimitReached("references", 12), 409, "cast_limit_reached"),
    (lambda: e.CastMemberInUse(2), 409, "cast_member_in_use"),
    (e.AudioVersionNotFound, 404, "audio_version_not_found"),
    (lambda: e.AudioTooShortForStoryboard(500), 409, "audio_too_short_for_storyboard"),
    (e.VersionNotFound, 404, "version_not_found"),
    (lambda: e.VersionKindMismatch("plan_version_id", "plan"), 422, "version_kind_mismatch"),
    (lambda: e.AudioVersionLimitReached(20), 409, "audio_version_limit_reached"),
    (e.AudioVersionIsCurrent, 409, "audio_version_is_current"),
    (e.AudioVersionIsReleased, 409, "audio_version_is_released"),
    (e.AudioVersionNotOnTrack, 422, "audio_version_not_on_track"),
    (e.AudioNotFromSuno, 409, "audio_not_from_suno"),
    (e.AudioHasNoLyrics, 409, "audio_has_no_lyrics"),
    (lambda: e.VersionHasAudio(2), 409, "version_has_audio"),
    # realized timelines (S3a)
    (e.TimelineNotFound, 404, "timeline_not_found"),
    (e.AudioHasNoPlan, 409, "audio_has_no_plan"),
    (e.TimelineUnchanged, 409, "timeline_unchanged"),
    (lambda: e.TimelineLimitReached(50), 409, "timeline_limit_reached"),
    (e.TimelineIsCurrent, 409, "timeline_is_current"),
    (e.TimelineHasChildren, 409, "timeline_has_children"),
    (lambda: e.AudioHasTimelines(2), 409, "audio_has_timelines"),
    (e.AnalysisNotFound, 404, "analysis_not_found"),
    (e.SunoAnalysisProcessing, 409, "suno_analysis_processing"),
    (e.SunoAnalysisUnavailable, 422, "suno_analysis_unavailable"),
    (e.SunoAnalysisMismatch, 422, "suno_analysis_mismatch"),
    (e.TimelineIncomplete, 409, "timeline_incomplete"),
    (lambda: e.TimelineHasStoryboards(2), 409, "timeline_has_storyboards"),
    (e.AudioHasNoTimeline, 409, "audio_has_no_timeline"),
    (e.TrackHasNoAudio, 409, "track_has_no_audio"),
    (e.StoryboardIsCurrent, 409, "storyboard_is_current"),
    (e.StoryboardHasChildren, 409, "storyboard_has_children"),
    (lambda: e.StoryboardLimitReached(50), 409, "storyboard_limit_reached"),
    (e.StoryboardNotFound, 404, "storyboard_not_found"),
    (e.TimelineInUseByRun, 409, "timeline_in_use_by_run"),
    (e.AudioInUseByRun, 409, "audio_in_use_by_run"),
    (e.StoryboardInvalid, 422, "storyboard_invalid"),
    (e.StoryboardInUseByRun, 409, "storyboard_in_use_by_run"),
    # Suno generation (S2b)
    (e.SunoGenerationLimit, 429, "suno_generation_limit"),
    (e.SunoGenerationBusy, 409, "suno_generation_busy"),
    (lambda: e.SunoSongLimitReached(100), 409, "suno_song_limit_reached"),
    (lambda: e.SunoFieldsOverLimit(["style"]), 422, "suno_fields_over_limit"),
    (e.SunoLyricsRequired, 422, "suno_lyrics_required"),
    (e.SunoVoiceAndVocalGender, 422, "suno_voice_and_vocal_gender"),
    (lambda: e.SunoVocalsOnInstrumental("voice_id"), 422, "suno_vocals_on_instrumental"),
    (e.SunoSongPending, 409, "suno_song_pending"),
    (e.SunoGenerationInProgress, 409, "suno_generation_in_progress"),
    # track releases (M3)
    (e.ReleaseNotFound, 404, "release_not_found"),
    (lambda: e.ReleaseLimitReached(50), 409, "release_limit_reached"),
    (e.ReleaseAlreadyExists, 409, "release_already_exists"),
    (e.ReleaseUrlInvalid, 422, "release_url_invalid"),
    (lambda: e.ReleaseInvalid("url"), 422, "release_invalid"),
    # shot takes (S4b)
    (e.ShotNotFound, 404, "shot_not_found"),
    (e.TakeNotFound, 404, "take_not_found"),
    (lambda: e.QuoteChanged(12), 409, "quote_changed"),
    (lambda: e.TakesQueueFull(60), 409, "takes_queue_full"),
    (lambda: e.ShotTakeLimit(20), 409, "shot_take_limit"),
    (lambda: e.ShotPromptTooLong("shot"), 422, "shot_prompt_too_long"),
    (e.TakeNotReady, 409, "take_not_ready"),
    (e.TakeExpired, 409, "take_expired"),
    (e.TakeIsPicked, 409, "take_is_picked"),
    (e.TakeInProgress, 409, "take_in_progress"),
    (e.TakesInProgress, 409, "takes_in_progress"),
    (e.StoryboardIncomplete, 409, "storyboard_incomplete"),
    (
        lambda: e.FinalCutNotReady([ShotProblem(UUID(int=1), StudioFinalCutShotReason.NO_PICK)]),
        409,
        "final_cut_not_ready",
    ),
    (lambda: e.FinalCutTooLarge(10, 5), 422, "final_cut_too_large"),
    (e.FinalCutQueueFull, 429, "final_cut_queue_full"),
    (lambda: e.FinalCutLimit(20), 409, "final_cut_limit"),
    (e.FinalCutInProgress, 409, "final_cut_in_progress"),
    (e.FinalCutNotFound, 404, "final_cut_not_found"),
    (e.AnalysisSourceNotFound, 422, "analysis_not_found"),
    (e.AudioAnalysisJobNotFound, 404, "audio_analysis_job_not_found"),
    (lambda: e.AudioTooLongForAnalysis({"max_seconds": 900}), 422, "audio_too_long_for_analysis"),
    (
        lambda: e.AudioAnalysisRateLimited({"reason": "active", "limit": 3}),
        429,
        "audio_analysis_rate_limited",
    ),
]


def _client(raiser: Callable[[], Exception]) -> TestClient[Litestar]:
    @get("/boom")
    async def boom() -> None:
        raise raiser()

    return TestClient(
        app=Litestar(
            route_handlers=[boom],
            exception_handlers={
                e.StudioError: studio_error_handler,
                Exception: global_exception_handler,
            },
        )
    )


@pytest.mark.parametrize(("factory", "status", "code"), CASES, ids=[c[2] for c in CASES])
def test_envelope_shape_and_status(
    factory: Callable[[], Exception], status: int, code: str
) -> None:
    with _client(factory) as client:
        resp = client.get("/boom")
    assert resp.status_code == status
    body = resp.json()
    assert body["error"] == code
    assert body["status_code"] == status
    assert isinstance(body["message"], str)
    assert body["message"]


@pytest.mark.parametrize(
    ("factory", "header"), [(e.SunoGenerationLimit, "3600"), (e.ChatFull, None)]
)
def test_retry_after_is_sent_only_by_the_errors_that_name_one(
    factory: Callable[[], Exception], header: str | None
) -> None:
    with _client(factory) as client:
        response = client.get("/boom")

    assert response.headers.get("retry-after") == header


def test_every_studio_error_subclass_is_covered() -> None:
    covered = {type(factory()) for factory, _, _ in CASES}
    declared = {
        cls
        for cls in vars(e).values()
        if isinstance(cls, type) and issubclass(cls, e.StudioError) and cls is not e.StudioError
    }
    assert declared == covered


def test_code_and_status_pairs_are_unique() -> None:
    codes = [(factory().code, status) for factory, status, _ in CASES]  # type: ignore[attr-defined]
    assert len(codes) == len(set(codes))


def test_the_analysis_errors_carry_their_numbers_and_nothing_else() -> None:
    with _client(lambda: e.AudioTooLongForAnalysis({"max_seconds": 900})) as client:
        too_long = client.get("/boom").json()
    with _client(lambda: e.AudioAnalysisRateLimited({"reason": "hourly", "limit": 20})) as client:
        limited = client.get("/boom").json()

    assert too_long["detail"] == {"max_seconds": 900}
    assert limited["detail"] == {"reason": "hourly", "limit": 20}


def test_detail_carries_issues_and_counts() -> None:
    with _client(lambda: e.StudioDocumentInvalid(_ISSUES)) as client:
        detail = client.get("/boom").json()["detail"]
    assert detail == {"issues": [{"path": "sections[0].label", "code": "reserved_characters"}]}
    with _client(
        lambda: e.ArtworkNotEligible(
            ArtworkIneligibleReason.NOT_SQUARE,
            asset="upload:00000000-0000-0000-0000-000000000001",
            width=1000,
            height=999,
            content_type="image/png",
        )
    ) as client:
        assert client.get("/boom").json()["detail"] == {
            "reason": "not_square",
            "asset": "upload:00000000-0000-0000-0000-000000000001",
            "width": 1000,
            "height": 999,
            "content_type": "image/png",
        }
    with _client(lambda: e.ArtistInUse(3)) as client:
        assert client.get("/boom").json()["detail"] == {"project_count": 3}
    with _client(lambda: e.VersionHasChildren(2)) as client:
        assert client.get("/boom").json()["detail"] == {"count": 2}
    with _client(lambda: e.VersionHasAudio(3)) as client:
        assert client.get("/boom").json()["detail"] == {"count": 3}
    with _client(lambda: e.AudioVersionLimitReached(20)) as client:
        assert client.get("/boom").json()["detail"] == {"limit": 20}
    with _client(lambda: e.VersionKindMismatch("lyrics_version_id", "lyrics")) as client:
        assert client.get("/boom").json()["detail"] == {
            "field": "lyrics_version_id",
            "expected": "lyrics",
        }
    with _client(lambda: e.TimelineLimitReached(50)) as client:
        assert client.get("/boom").json()["detail"] == {"limit": 50}
    with _client(lambda: e.AudioHasTimelines(2)) as client:
        assert client.get("/boom").json()["detail"] == {"count": 2}
    with _client(lambda: e.SunoVocalsOnInstrumental("vocal_gender")) as client:
        assert client.get("/boom").json()["detail"] == {"field": "vocal_gender"}
    with _client(lambda: e.AudioTooShortForStoryboard(500)) as client:
        assert client.get("/boom").json()["detail"] == {"min_ms": 500}
    for factory in (e.TimelineNotFound, e.TimelineIsCurrent, e.TimelineHasChildren):
        with _client(factory) as client:
            assert client.get("/boom").json()["detail"] is None
    with _client(e.StudioNotFound) as client:
        assert client.get("/boom").json()["detail"] is None


def test_schema_errors_are_not_studio_errors_and_surface_as_500() -> None:
    assert not issubclass(e.StudioDocumentSchemaError, e.StudioError)
    with _client(lambda: e.StudioDocumentSchemaError("schema_version 9")) as client:
        resp = client.get("/boom")
    assert resp.status_code == 500
    assert "schema_version" not in resp.text


def test_handler_logs_only_the_code_not_the_payload() -> None:
    issue = e.DocumentIssue("sections[0].label", "reserved_characters")
    with capture_logs() as logs, _client(lambda: e.StudioDocumentInvalid((issue,))) as client:
        client.get("/boom")
    events = [log for log in logs if log["event"] == "studio.error"]
    assert len(events) == 1
    assert events[0]["code"] == "document_invalid"
    assert events[0]["log_level"] == "warning"
    assert "issues" not in events[0]
    assert msgspec.json.encode(events[0]).find(b"reserved_characters") == -1
