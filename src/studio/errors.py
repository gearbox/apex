"""Studio domain errors.

Every client-facing studio failure is a :class:`StudioError`: a stable machine ``code``, an HTTP
``status_code`` and an optional structured ``detail``. One exception handler in ``src/api/app.py``
turns any of them into an ``ErrorEnvelope`` — no per-route try/except ladders (P1-8).

Messages are static strings: they never echo user-supplied text (names, tags, lyrics, ideas), so
nothing here can leak content into logs or error bodies.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Literal

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from src.core.enums import ArtworkIneligibleReason
    from src.studio.final_cut import ShotProblem

__all__ = [
    "AnalysisNotFound",
    "AnalysisSourceNotFound",
    "ArtistBusy",
    "ArtistInUse",
    "ArtistLimitReached",
    "ArtistNameConflict",
    "ArtistNotFound",
    "ArtworkNotEligible",
    "AssetNotEligible",
    "AssetNotFound",
    "AudioAnalysisJobNotFound",
    "AudioAnalysisRateLimited",
    "AudioHasNoLyrics",
    "AudioHasNoPlan",
    "AudioHasNoTimeline",
    "AudioHasTimelines",
    "AudioInUseByRun",
    "AudioNotFromSuno",
    "AudioTooLongForAnalysis",
    "AudioTooShortForStoryboard",
    "AudioVersionIsCurrent",
    "AudioVersionIsReleased",
    "AudioVersionLimitReached",
    "AudioVersionNotFound",
    "AudioVersionNotOnTrack",
    "CastLabelTaken",
    "CastLimitReached",
    "CastLookNameTaken",
    "CastLookNotFound",
    "CastMemberInUse",
    "CastMemberNotFound",
    "CastNameTaken",
    "CastReferenceNotFound",
    "ChatBusy",
    "ChatFull",
    "ChatLimitReached",
    "ChatNotFound",
    "ChatRateLimited",
    "ChatReplyInProgress",
    "DocumentIssue",
    "FinalCutInProgress",
    "FinalCutLimit",
    "FinalCutNotFound",
    "FinalCutNotReady",
    "FinalCutQueueFull",
    "FinalCutTooLarge",
    "IdempotencyConflict",
    "IdempotencyKeyRequired",
    "ImportInvalid",
    "InvalidAssetRef",
    "InvalidCursor",
    "InvalidReferenceOrder",
    "LyricsIncompatibleWithPlan",
    "LyricsRequired",
    "LyricsVersionNotFound",
    "MemoryDraftInProgress",
    "MemoryDraftNotFound",
    "MemoryLimitReached",
    "MemoryNotFound",
    "MessageNotComplete",
    "MessageNotFound",
    "ParentVersionNotFound",
    "PlanRequired",
    "PlanVersionNotFound",
    "ProjectHasTracks",
    "QuoteChanged",
    "RealizedPlanRequired",
    "ReleaseAlreadyExists",
    "ReleaseInvalid",
    "ReleaseLimitReached",
    "ReleaseNotFound",
    "ReleaseUrlInvalid",
    "RunInProgress",
    "RunLimitReached",
    "RunNotCancellable",
    "RunNotFound",
    "RunRateLimited",
    "ShotNotFound",
    "ShotPromptTooLong",
    "ShotTakeLimit",
    "StoryboardHasChildren",
    "StoryboardInUseByRun",
    "StoryboardIncomplete",
    "StoryboardInvalid",
    "StoryboardIsCurrent",
    "StoryboardLimitReached",
    "StoryboardNotFound",
    "StudioDocumentInvalid",
    "StudioDocumentSchemaError",
    "StudioError",
    "StudioNotFound",
    "SunoAnalysisMismatch",
    "SunoAnalysisProcessing",
    "SunoAnalysisUnavailable",
    "SunoFieldsOverLimit",
    "SunoGenerationBusy",
    "SunoGenerationInProgress",
    "SunoGenerationLimit",
    "SunoLyricsRequired",
    "SunoSongLimitReached",
    "SunoSongPending",
    "SunoVocalsOnInstrumental",
    "SunoVoiceAndVocalGender",
    "TakeExpired",
    "TakeInProgress",
    "TakeIsPicked",
    "TakeNotFound",
    "TakeNotReady",
    "TakesInProgress",
    "TakesQueueFull",
    "TimelineHasChildren",
    "TimelineHasStoryboards",
    "TimelineInUseByRun",
    "TimelineIncomplete",
    "TimelineIsCurrent",
    "TimelineLimitReached",
    "TimelineNotFound",
    "TimelineUnchanged",
    "TrackHasNoAudio",
    "TrackLimitReached",
    "TrackOrderMismatch",
    "VersionHasAudio",
    "VersionHasChildren",
    "VersionInUseByRun",
    "VersionIsCurrent",
    "VersionIsLyricsBase",
    "VersionKindMismatch",
    "VersionLimitReached",
    "VersionNotFound",
    "VersionUnchanged",
]


@dataclass(frozen=True, slots=True)
class DocumentIssue:
    """One validation problem: where (``path``) and what (``code``).

    ``path`` looks like ``sections[2].style.tags[1]``. It never contains document text.
    """

    path: str
    code: str


def _issues_detail(issues: tuple[DocumentIssue, ...]) -> dict[str, object]:
    return {"issues": [{"path": issue.path, "code": issue.code} for issue in issues]}


class StudioError(Exception):
    """Base of all client-facing studio errors."""

    code: ClassVar[str] = "studio_error"
    status_code: ClassVar[int] = 400
    message: ClassVar[str] = "Studio request failed."
    retry_after: ClassVar[int | None] = None
    """Seconds for the ``Retry-After`` header; ``None`` sends none."""

    def __init__(self, detail: dict[str, object] | None = None) -> None:
        super().__init__(self.code)
        self.detail = detail


# --- 404 -------------------------------------------------------------------------------------


class StudioNotFound(StudioError):
    """The resource does not exist, or belongs to another user/product."""

    code = "not_found"
    status_code = 404
    message = "Resource not found."


class ArtistNotFound(StudioError):
    code = "artist_not_found"
    status_code = 404
    message = "Artist not found."


class ParentVersionNotFound(StudioError):
    """The parent version is missing, or belongs to another track or kind."""

    code = "parent_version_not_found"
    status_code = 404
    message = "Parent version not found on this track."


class PlanVersionNotFound(StudioError):
    """The plan version a lyrics version is based on is missing, or is not a plan of this track."""

    code = "plan_version_not_found"
    status_code = 404
    message = "Plan version not found on this track."


class LyricsVersionNotFound(StudioError):
    """The lyrics version a revision works on is missing, or is not a lyrics version of this track."""

    code = "lyrics_version_not_found"
    status_code = 404
    message = "Lyrics version not found on this track."


class MemoryNotFound(StudioError):
    """No such memory for the caller (unknown, or another artist's / user's / product's)."""

    code = "memory_not_found"
    status_code = 404
    message = "Memory not found."


class RunNotFound(StudioError):
    """No such run for the caller."""

    code = "run_not_found"
    status_code = 404
    message = "Run not found."


# --- cast (S1-P3) -----------------------------------------------------------------------------


class CastMemberNotFound(StudioError):
    """No such cast member for the caller (unknown, another user's, another product's)."""

    code = "cast_member_not_found"
    status_code = 404
    message = "Cast member not found."


class CastReferenceNotFound(StudioError):
    """No such reference on this cast member."""

    code = "cast_reference_not_found"
    status_code = 404
    message = "Cast reference not found."


class CastLookNotFound(StudioError):
    """No such look on this cast member."""

    code = "cast_look_not_found"
    status_code = 404
    message = "Cast look not found."


class VersionNotFound(StudioError):
    """A plan / lyrics version a request links to is not a version of this track."""

    code = "version_not_found"
    status_code = 404
    message = "Version not found on this track."


class AudioVersionNotFound(StudioError):
    """No such audio version for the caller (unknown, another track's, user's or product's)."""

    code = "audio_version_not_found"
    status_code = 404
    message = "Audio version not found."


class TimelineNotFound(StudioError):
    """No such timeline for the caller (unknown, another audio version's, user's or product's)."""

    code = "timeline_not_found"
    status_code = 404
    message = "Timeline not found."


class AssetNotFound(StudioError):
    """The library asset is missing, or owned by another user or another product (all the same)."""

    code = "asset_not_found"
    status_code = 404
    message = "Library asset not found."


class AssetNotEligible(StudioError):
    """The library asset cannot be used as a reference; ``detail.reason`` says why.

    ``reason`` is one of ``derivative``, ``media_kind_not_accepted``, ``job_not_available``.
    """

    code = "asset_not_eligible"
    status_code = 422
    message = "The library asset cannot be used as a reference."

    def __init__(self, reason: str) -> None:
        super().__init__({"reason": reason})


class ArtworkNotEligible(StudioError):
    """The image is held fine but cannot be artwork; ``detail.reason`` says why (RK-4, RK-12)."""

    code = "artwork_not_eligible"
    status_code = 422
    message = "The image cannot be used as artwork."

    def __init__(
        self,
        reason: ArtworkIneligibleReason,
        *,
        asset: str,
        width: int | None,
        height: int | None,
        content_type: str,
    ) -> None:
        super().__init__(
            {
                "reason": reason.value,
                "asset": asset,
                "width": width,
                "height": height,
                "content_type": content_type,
            }
        )


# --- 400 / 422 -------------------------------------------------------------------------------


class VersionKindMismatch(StudioError):
    """A realized-version link names a version of the other kind (a lyrics id as the plan link).

    ``detail`` is ``{"field": "plan_version_id" | "lyrics_version_id", "expected": "plan" |
    "lyrics"}`` - names only, never document text.
    """

    code = "version_kind_mismatch"
    status_code = 422
    message = "The version is not of the kind this link takes."

    def __init__(self, field: str, expected: str) -> None:
        super().__init__({"field": field, "expected": expected})


class IdempotencyKeyRequired(StudioError):
    """``POST .../runs`` needs a usable ``Idempotency-Key`` header (1-128 characters)."""

    code = "idempotency_key_required"
    status_code = 400
    message = "An Idempotency-Key header of 1 to 128 characters is required."


class InvalidCursor(StudioError):
    code = "invalid_cursor"
    status_code = 400
    message = "Invalid pagination cursor."


class InvalidAssetRef(StudioError):
    """A query parameter that must be an asset ref (``upload:<uuid>`` / ``output:<uuid>``) is not."""

    code = "invalid_asset_ref"
    status_code = 400
    message = "Invalid asset reference."


class StudioDocumentInvalid(StudioError):
    """A document (or artist style) failed validation; carries *all* issues (P1-6)."""

    code = "document_invalid"
    status_code = 422
    message = "The document is invalid."

    def __init__(self, issues: tuple[DocumentIssue, ...]) -> None:
        super().__init__(_issues_detail(issues))
        self.issues = issues


class ImportInvalid(StudioError):
    """Pasted Suno text cannot become a plan / lyrics; carries *all* issues and where they are.

    ``issues`` addresses the offending value (``lyrics[7]``, ``plan.sections[2].label``,
    ``plan.global_style.tags[1]``, ``lyrics.sections[0].lines[3].text``, ``language``). Where the
    value came from a line of the pasted Lyrics, ``source_lines`` maps the same path to that
    1-based line: an ``int``, or a list of them when one issue stands for several lines
    (``instrumental_with_lyric_lines``). Neither ever contains pasted text.
    """

    code = "import_invalid"
    status_code = 422
    message = "The pasted text cannot be imported."

    def __init__(
        self,
        issues: tuple[DocumentIssue, ...],
        source_lines: Mapping[str, int | tuple[int, ...]] | None = None,
    ) -> None:
        lines = {
            path: list(line) if isinstance(line, tuple) else line
            for path, line in (source_lines or {}).items()
        }
        super().__init__({**_issues_detail(issues), "source_lines": lines})
        self.issues = issues
        self.source_lines = dict(source_lines or {})


class TrackOrderMismatch(StudioError):
    """The submitted track id list is not exactly the project's track set."""

    code = "track_order_mismatch"
    status_code = 422
    message = "The track order must list every track of the project exactly once."


class InvalidReferenceOrder(StudioError):
    """The submitted reference id list is not exactly the member's reference set."""

    code = "invalid_order"
    status_code = 422
    message = "The reference order must list every reference of the cast member exactly once."


# --- 409 -------------------------------------------------------------------------------------


class ArtistNameConflict(StudioError):
    code = "artist_name_conflict"
    status_code = 409
    message = "An artist with this name already exists."


class ArtistLimitReached(StudioError):
    code = "artist_limit_reached"
    status_code = 409
    message = "The maximum number of artists has been reached."


class ArtistInUse(StudioError):
    code = "artist_in_use"
    status_code = 409
    message = "The artist is used by one or more projects."

    def __init__(self, project_count: int | None = None) -> None:
        super().__init__(None if project_count is None else {"project_count": project_count})


class MemoryLimitReached(StudioError):
    """The artist already holds the maximum number of active memories."""

    code = "memory_limit_reached"
    status_code = 409
    message = "The maximum number of active memories for this artist has been reached."


class CastNameTaken(StudioError):
    code = "cast_name_taken"
    status_code = 409
    message = "A cast member with this name already exists."


class CastLabelTaken(StudioError):
    code = "cast_label_taken"
    status_code = 409
    message = "This cast member already has a reference with this label."


class CastLookNameTaken(StudioError):
    code = "cast_look_name_taken"
    status_code = 409
    message = "This cast member already has a look with this name."


class CastLimitReached(StudioError):
    """A cap was reached; ``detail`` is ``{"kind": "members" | "references" | "looks", "limit"}``."""

    code = "cast_limit_reached"
    status_code = 409
    message = "The maximum number of cast items has been reached."

    def __init__(self, kind: str, limit: int) -> None:
        super().__init__({"kind": kind, "limit": limit})


class CastMemberInUse(StudioError):
    """An artist uses the member as its performer; ``detail.blockers`` counts them (D12 shape)."""

    code = "cast_member_in_use"
    status_code = 409
    message = "The cast member is the performer of one or more artists."

    def __init__(self, artist_count: int) -> None:
        super().__init__({"blockers": [{"code": "artists", "count": artist_count}]})


class AudioVersionLimitReached(StudioError):
    """A track holds at most ``limit`` audio versions; ``detail`` is ``{"limit": n}``."""

    code = "audio_version_limit_reached"
    status_code = 409
    message = "The maximum number of audio versions for this track has been reached."

    def __init__(self, limit: int) -> None:
        super().__init__({"limit": limit})


class AudioVersionIsCurrent(StudioError):
    code = "audio_version_is_current"
    status_code = 409
    message = "The audio version is the track's current audio."


class AudioVersionIsReleased(StudioError):
    code = "audio_version_is_released"
    status_code = 409
    message = "The audio version is named by a track release."


class AudioVersionNotOnTrack(StudioError):
    code = "audio_version_not_on_track"
    status_code = 422
    message = "The audio version is not on this track."


class ReleaseNotFound(StudioError):
    code = "release_not_found"
    status_code = 404
    message = "Track release not found."


class ReleaseLimitReached(StudioError):
    """A track holds at most ``limit`` release records."""

    code = "release_limit_reached"
    status_code = 409
    message = "The maximum number of releases for this track has been reached."

    def __init__(self, limit: int) -> None:
        super().__init__({"limit": limit})


class ReleaseAlreadyExists(StudioError):
    code = "release_already_exists"
    status_code = 409
    message = "A release with this destination and URL already exists for the track."


class ReleaseUrlInvalid(StudioError):
    code = "release_url_invalid"
    status_code = 422
    message = "The release URL must be a valid HTTPS URL."


class ReleaseInvalid(StudioError):
    """A release field or combination of fields is invalid."""

    code = "release_invalid"
    status_code = 422
    message = "The track release is invalid."

    def __init__(self, field: str) -> None:
        super().__init__({"field": field})


class AudioNotFromSuno(StudioError):
    """Only an audio version imported from Suno has an associated Suno song."""

    code = "audio_not_from_suno"
    status_code = 409
    message = "The audio version was not imported from Suno."


class AudioHasNoLyrics(StudioError):
    """Timing places lyric lines; this audio version links no lyrics."""

    code = "audio_has_no_lyrics"
    status_code = 409
    message = "The audio version is not linked to lyrics."


# --- realized timelines (S3a) -----------------------------------------------------------------


class AudioHasNoPlan(StudioError):
    """A timeline places the sections of the plan its audio version links; this one links none."""

    code = "audio_has_no_plan"
    status_code = 409
    message = "The audio version is not linked to a plan."


class TimelineUnchanged(StudioError):
    """The content equals its parent's: there is nothing new to version."""

    code = "timeline_unchanged"
    status_code = 409
    message = "The timeline is identical to the parent timeline."


class TimelineLimitReached(StudioError):
    """An audio version holds at most ``limit`` timelines; ``detail`` is ``{"limit": n}``."""

    code = "timeline_limit_reached"
    status_code = 409
    message = "The maximum number of timelines for this audio version has been reached."

    def __init__(self, limit: int) -> None:
        super().__init__({"limit": limit})


class TimelineIsCurrent(StudioError):
    code = "timeline_is_current"
    status_code = 409
    message = "The timeline is the audio version's current timeline."


class TimelineHasChildren(StudioError):
    code = "timeline_has_children"
    status_code = 409
    message = "Other timelines were derived from this timeline."


class AudioHasTimelines(StudioError):
    """The plan / lyrics links of an audio version are frozen once it has a timeline (S3-5);
    ``detail.count`` says how many it has."""

    code = "audio_has_timelines"
    status_code = 409
    message = "The audio version has timelines, so its plan and lyrics links cannot change."

    def __init__(self, count: int) -> None:
        super().__init__({"count": count})


class ProjectHasTracks(StudioError):
    code = "project_has_tracks"
    status_code = 409
    message = "The project still has tracks."


class TrackLimitReached(StudioError):
    code = "track_limit_reached"
    status_code = 409
    message = "The maximum number of tracks per project has been reached."


class VersionLimitReached(StudioError):
    code = "version_limit_reached"
    status_code = 409
    message = "The maximum number of versions for this document has been reached."


class VersionUnchanged(StudioError):
    """The content equals its parent's — there is nothing new to version."""

    code = "version_unchanged"
    status_code = 409
    message = "The content is identical to the parent version."


class PlanRequired(StudioError):
    code = "plan_required"
    status_code = 409
    message = "The track needs a plan first."


class RealizedPlanRequired(PlanRequired):
    """Audio that realizes lyrics must also name the plan they were written for."""

    status_code = 422
    message = "Audio linked to lyrics also needs its plan."


class LyricsRequired(StudioError):
    """A revision needs lyrics, and the track has none (and none was named)."""

    code = "lyrics_required"
    status_code = 409
    message = "The track needs lyrics first."


class LyricsIncompatibleWithPlan(StudioError):
    """The (plan, lyrics) pair is incompatible; ``detail.issues`` says why."""

    code = "lyrics_incompatible_with_plan"
    status_code = 409
    message = "The lyrics do not fit the plan."

    def __init__(self, issues: tuple[DocumentIssue, ...]) -> None:
        super().__init__(_issues_detail(issues))
        self.issues = issues


class RunInProgress(StudioError):
    """The track already has a queued or running run (also: the track cannot be deleted)."""

    code = "run_in_progress"
    status_code = 409
    message = "The track already has a run in progress."


class RunLimitReached(StudioError):
    """The user already has the maximum number of queued or running runs."""

    code = "run_limit_reached"
    status_code = 409
    message = "The maximum number of active runs has been reached."


class RunNotCancellable(StudioError):
    """Only a ``queued`` run can be cancelled."""

    code = "run_not_cancellable"
    status_code = 409
    message = "Only a queued run can be cancelled."


class IdempotencyConflict(StudioError):
    """The Idempotency-Key was already used for a different request."""

    code = "idempotency_conflict"
    status_code = 409
    message = "This Idempotency-Key was already used with a different request."


class RunRateLimited(StudioError):
    """Too many runs created in the last hour."""

    code = "run_rate_limited"
    status_code = 429
    message = "Too many runs were started recently; try again later."


# --- artist chat (S1-P2c) ---------------------------------------------------------------------


class ChatNotFound(StudioError):
    """No such chat for the caller (unknown, another user's, another product's)."""

    code = "chat_not_found"
    status_code = 404
    message = "Chat not found."


class MessageNotFound(StudioError):
    """No such chat message for the caller."""

    code = "message_not_found"
    status_code = 404
    message = "Message not found."


class MemoryDraftNotFound(StudioError):
    """No such memory draft for the caller."""

    code = "memory_draft_not_found"
    status_code = 404
    message = "Memory draft not found."


class ChatLimitReached(StudioError):
    """The artist already has the maximum number of chats."""

    code = "chat_limit_reached"
    status_code = 409
    message = "The artist has the maximum number of chats."


class ChatFull(StudioError):
    """The chat holds the maximum number of messages: start a new chat."""

    code = "chat_full"
    status_code = 409
    message = "This chat is full; start a new chat."


class ChatReplyInProgress(StudioError):
    """One reply at a time per chat: the previous message has not been answered yet."""

    code = "chat_reply_in_progress"
    status_code = 409
    message = "The artist is still answering the previous message."


class ChatBusy(StudioError):
    """A chat with a pending reply or memory draft cannot be deleted."""

    code = "chat_busy"
    status_code = 409
    message = "The chat has a reply or a memory draft in progress."


class ArtistBusy(StudioError):
    """An artist with a pending chat reply or memory draft cannot be deleted (S1-P2c R1).

    The cascade ``artist → chats → messages / drafts`` would delete a paid, pending row whose
    reservation then never gets refunded; the user retries in a few seconds, as for ``ChatBusy``.
    """

    code = "artist_busy"
    status_code = 409
    message = "The artist has a chat reply or memory draft in progress."


class MemoryDraftInProgress(StudioError):
    """A draft of this message is already being written."""

    code = "memory_draft_in_progress"
    status_code = 409
    message = "A memory draft of this message is already in progress."


class MessageNotComplete(StudioError):
    """Only a ``complete`` message can be the source of a memory draft."""

    code = "message_not_complete"
    status_code = 422
    message = "Only a completed message can be turned into a memory draft."


class ChatRateLimited(StudioError):
    """Too many replies and drafts pending, or created in the last hour."""

    code = "chat_rate_limited"
    status_code = 429
    message = "Too many chat requests were made recently; try again later."


class VersionIsCurrent(StudioError):
    code = "version_is_current"
    status_code = 409
    message = "The version is the track's current version."


class VersionHasChildren(StudioError):
    code = "version_has_children"
    status_code = 409
    message = "Other versions were derived from this version."

    def __init__(self, count: int) -> None:
        super().__init__({"count": count})


class VersionInUseByRun(StudioError):
    """An active run takes this version as its input: deleting it would lose the paid result."""

    code = "version_in_use_by_run"
    status_code = 409
    message = "A run in progress is working on this version."


class VersionHasAudio(StudioError):
    """Audio versions realize this plan / lyrics version; ``detail.count`` says how many."""

    code = "version_has_audio"
    status_code = 409
    message = "Audio versions are linked to this version."

    def __init__(self, count: int) -> None:
        super().__init__({"count": count})


class VersionIsLyricsBase(StudioError):
    code = "version_is_lyrics_base"
    status_code = 409
    message = "Lyrics versions are based on this plan version."

    def __init__(self, count: int) -> None:
        super().__init__({"count": count})


# --- Suno generation (S2b) --------------------------------------------------------------------
#
# The request side raises these; it never imports the Suno adapter. Failures of a generation after
# it was accepted are not errors of a request: they are the generation's ``error_code``.


class SunoGenerationLimit(StudioError):
    """Too many generations were accepted in the last hour (the usage ledger, so deleting
    nothing gives the allowance back)."""

    code = "suno_generation_limit"
    status_code = 429
    message = "Too many songs were generated recently; try again later."
    retry_after = 3600


class SunoGenerationBusy(StudioError):
    code = "suno_generation_busy"
    status_code = 409
    message = "Wait for a generation in progress to finish first."


class SunoSongLimitReached(StudioError):
    """A track holds at most ``limit`` song versions (dismiss some); ``detail`` is
    ``{"limit": n}``."""

    code = "suno_song_limit_reached"
    status_code = 409
    message = "The track has the maximum number of generated songs; dismiss some first."

    def __init__(self, limit: int) -> None:
        super().__init__({"limit": limit})


class SunoFieldsOverLimit(StudioError):
    """Suno would refuse the request: ``detail.fields`` names every Suno field of the export
    (``style``, ``exclude``, ``lyrics``) that is over its limit."""

    code = "suno_fields_over_limit"
    status_code = 422
    message = "Some fields are longer than Suno takes."

    def __init__(self, fields: list[str]) -> None:
        super().__init__({"fields": fields})


class SunoLyricsRequired(StudioError):
    code = "suno_lyrics_required"
    status_code = 422
    message = "A song that is not instrumental needs lyrics."


class SunoVoiceAndVocalGender(StudioError):
    """Suno takes one of the two: send ``voice_id: null`` to use a gender with an artist that has
    a default voice."""

    code = "suno_voice_and_vocal_gender"
    status_code = 422
    message = "Choose a voice or a vocal gender, not both."


class SunoVocalsOnInstrumental(StudioError):
    """Vocals asked of an instrumental plan: a voice, which Suno sings whenever it is given one,
    overriding ``instrumental``, or a vocal gender, whose effect on an instrumental is not
    recorded. Either is refused rather than paid for; ``detail`` is
    ``{"field": "voice_id" | "vocal_gender"}``."""

    code = "suno_vocals_on_instrumental"
    status_code = 422
    message = "An instrumental song takes no vocals."

    def __init__(self, field: Literal["voice_id", "vocal_gender"]) -> None:
        super().__init__({"field": field})


class SunoSongPending(StudioError):
    """The song's generation is still being worked on: dismiss it when it has finished."""

    code = "suno_song_pending"
    status_code = 409
    message = "The song is still being generated."


class SunoGenerationInProgress(StudioError):
    """The track has a ``queued`` or ``submitted`` generation, so it cannot be deleted: the
    cascade would remove the songs Suno is making, or has made, on the user's credits."""

    code = "suno_generation_in_progress"
    status_code = 409
    message = "The track has a Suno generation in progress."


# --- 500-class (never a StudioError: must reach the global handler and be logged loudly) ------


class StudioDocumentSchemaError(Exception):
    """A stored document has a ``schema_version`` this code cannot decode — a deployment bug.

    Deliberately *not* a :class:`StudioError`: it must surface as a 500 with a traceback, never as
    a silent fallback decode.
    """


class AnalysisNotFound(StudioError):
    code = "analysis_not_found"
    status_code = 404
    message = "No analysis is available for this audio version."


class AnalysisSourceNotFound(StudioError):
    """The audio version has no analysis from the source the caller wants to choose."""

    code = "analysis_not_found"
    status_code = 422
    message = "This audio version has no analysis from that source."


class AudioAnalysisJobNotFound(StudioError):
    code = "audio_analysis_job_not_found"
    status_code = 404
    message = "Analysis job not found."


class AudioTooLongForAnalysis(StudioError):
    """The audio is longer than ``detail.max_seconds``, the longest that may be analyzed."""

    code = "audio_too_long_for_analysis"
    status_code = 422
    message = "This audio is too long to analyze."


class AudioAnalysisRateLimited(StudioError):
    """Too many analyses: ``detail.reason`` is ``active`` (too many at once) or ``hourly``."""

    code = "audio_analysis_rate_limited"
    status_code = 429
    message = "Too many audio analyses; wait for one to finish or try again later."


class SunoAnalysisProcessing(StudioError):
    code = "suno_analysis_processing"
    status_code = 409
    message = "Suno is still preparing the audio analysis."
    retry_after = 30


class SunoAnalysisUnavailable(StudioError):
    code = "suno_analysis_unavailable"
    status_code = 422
    message = "Suno has no usable beats or sections for this song."


class SunoAnalysisMismatch(StudioError):
    code = "suno_analysis_mismatch"
    status_code = 422
    message = "The Suno analysis duration does not match the audio."


class TimelineIncomplete(StudioError):
    code = "timeline_incomplete"
    status_code = 409
    message = "A storyboard requires a complete timeline."


class TimelineHasStoryboards(StudioError):
    code = "timeline_has_storyboards"
    status_code = 409
    message = "Storyboard versions use this timeline."

    def __init__(self, count: int) -> None:
        super().__init__({"count": count})


class AudioHasNoTimeline(StudioError):
    code = "audio_has_no_timeline"
    status_code = 409
    message = "The audio version has no current timeline."


class AudioTooShortForStoryboard(StudioError):
    code = "audio_too_short_for_storyboard"
    status_code = 409
    message = "The audio is too short for a storyboard shot."

    def __init__(self, min_ms: int) -> None:
        super().__init__({"min_ms": min_ms})


class TrackHasNoAudio(StudioError):
    code = "track_has_no_audio"
    status_code = 409
    message = "The track has no current audio version."


class StoryboardIsCurrent(StudioError):
    code = "storyboard_is_current"
    status_code = 409
    message = "The storyboard is the audio version's current storyboard."


class StoryboardHasChildren(StudioError):
    code = "storyboard_has_children"
    status_code = 409
    message = "Other storyboard versions were derived from this storyboard."


class StoryboardLimitReached(StudioError):
    code = "storyboard_limit_reached"
    status_code = 409
    message = "The maximum number of storyboards for this audio version has been reached."

    def __init__(self, limit: int) -> None:
        super().__init__({"limit": limit})


class StoryboardNotFound(StudioError):
    code = "storyboard_not_found"
    status_code = 404
    message = "Storyboard not found."


class TimelineInUseByRun(StudioError):
    code = "timeline_in_use_by_run"
    status_code = 409
    message = "An active storyboard run uses this timeline."


class AudioInUseByRun(StudioError):
    code = "audio_in_use_by_run"
    status_code = 409
    message = "An active run uses this audio version."


class StoryboardInvalid(StudioError):
    code = "storyboard_invalid"
    status_code = 422
    message = "The director could not produce a valid storyboard."


# --- shot takes (S4b) -------------------------------------------------------------------------


class ShotNotFound(StudioError):
    """The storyboard has no shot with this id."""

    code = "shot_not_found"
    status_code = 404
    message = "Shot not found in this storyboard."


class TakeNotFound(StudioError):
    """No such take for the caller (unknown, another user's or product's, or another audio's)."""

    code = "take_not_found"
    status_code = 404
    message = "Take not found."


class QuoteChanged(StudioError):
    """The price changed between the quote and the render; ``detail.total_tokens`` is the new one."""

    code = "quote_changed"
    status_code = 409
    message = "The price changed since the quote; confirm the new price."

    def __init__(self, total_tokens: int) -> None:
        super().__init__({"total_tokens": total_tokens})


class TakesQueueFull(StudioError):
    """The user already has the most takes they may have queued or rendering (``detail.limit``)."""

    code = "takes_queue_full"
    status_code = 409
    message = "Too many takes are queued or rendering; wait for some to finish."

    def __init__(self, limit: int) -> None:
        super().__init__({"limit": limit})


class ShotTakeLimit(StudioError):
    """A shot already has the most takes it may keep (``detail.limit``): delete some first."""

    code = "shot_take_limit"
    status_code = 409
    message = "A shot has the maximum number of takes; delete some first."

    def __init__(self, limit: int) -> None:
        super().__init__({"limit": limit})


class ShotPromptTooLong(StudioError):
    """The take prompt is longer than the video model takes. Never truncated: the user edits it."""

    code = "shot_prompt_too_long"
    status_code = 422
    message = "The prompt is too long for a video take; shorten it."

    def __init__(self, shot_id: str) -> None:
        super().__init__({"shot_id": shot_id})


class TakeNotReady(StudioError):
    """The take has no finished video yet (queued, rendering, failed), so it cannot be picked, or
    shown in the library before its job exists."""

    code = "take_not_ready"
    status_code = 409
    message = "The take is not ready."


class TakeExpired(StudioError):
    """The take's video is gone (retention or a deleted job): it cannot be picked."""

    code = "take_expired"
    status_code = 409
    message = "The take's video has expired."


class TakeIsPicked(StudioError):
    """A picked take cannot be deleted: unpick it first."""

    code = "take_is_picked"
    status_code = 409
    message = "The take is picked for its shot; pick another or none first."


class TakeInProgress(StudioError):
    """A queued or rendering take cannot be deleted (it is paid for, or about to be)."""

    code = "take_in_progress"
    status_code = 409
    message = "The take is queued or rendering."


class TakesInProgress(StudioError):
    """An audio version or track with a queued or rendering take cannot be deleted: the cascade
    would remove paid work while it is in flight (the S2b G1 lesson)."""

    code = "takes_in_progress"
    status_code = 409
    message = "Takes are queued or rendering; wait for them to finish."


class StoryboardIncomplete(StudioError):
    """Only a storyboard whose shots cover the whole song can be cut into a music video."""

    code = "storyboard_incomplete"
    status_code = 409
    message = "The storyboard's shots do not cover the whole song yet."


class FinalCutNotReady(StudioError):
    """Some shot has no usable pick; ``detail.shots`` is ``[{shot_id, reason}]`` in order."""

    code = "final_cut_not_ready"
    status_code = 409
    message = "Every shot needs a picked take that still fits it."

    def __init__(self, shots: Sequence[ShotProblem]) -> None:
        super().__init__(
            {
                "shots": [
                    {"shot_id": str(shot.shot_id), "reason": shot.reason.value} for shot in shots
                ]
            }
        )


class FinalCutTooLarge(StudioError):
    """The cut could exceed the file budget; choose a lower resolution."""

    code = "final_cut_too_large"
    status_code = 422
    message = "The video would be too large at this resolution; choose a lower one."

    def __init__(self, estimated_max_bytes: int, max_bytes: int) -> None:
        super().__init__({"estimated_max_bytes": estimated_max_bytes, "max_bytes": max_bytes})


class FinalCutQueueFull(StudioError):
    """The user already has the most cuts they may have queued or running."""

    code = "final_cut_queue_full"
    status_code = 429
    message = "Too many videos are being assembled; wait for one to finish."


class FinalCutLimit(StudioError):
    """An audio version keeps at most ``detail.limit`` cuts: delete some first."""

    code = "final_cut_limit"
    status_code = 409
    message = "This audio version has the maximum number of videos; delete some first."

    def __init__(self, limit: int) -> None:
        super().__init__({"limit": limit})


class FinalCutInProgress(StudioError):
    """A queued or running cut is paid work: it, its audio version and its track cannot go."""

    code = "final_cut_in_progress"
    status_code = 409
    message = "A video is being assembled; wait for it to finish."


class FinalCutNotFound(StudioError):
    code = "final_cut_not_found"
    status_code = 404
    message = "Video not found."


class StoryboardInUseByRun(StudioError):
    """An active shot-prompt run reads this storyboard: deleting it would lose the paid result."""

    code = "storyboard_in_use_by_run"
    status_code = 409
    message = "A run in progress is working on this storyboard."
