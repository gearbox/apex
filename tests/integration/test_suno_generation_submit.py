"""Submitting, reading and dismissing Suno generations (S2b, prompt §6, §7.2, §11.3, §11.6, §11.8).

Real: the controller, guards, product middleware, the studio services and renderer, the account
service and the database. Faked: Suno (which this path must never call) and the event bus.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import msgspec
import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import delete, event, select, text, update
from structlog.testing import capture_logs

from src.api.routes.studio_tracks import StudioTrackController
from src.api.schemas.studio import ArtistPatch
from src.api.schemas.studio_suno import SunoGenerationCreate
from src.core.enums import (
    ExternalLinkStatus,
    StudioSectionKind,
    SunoGenerationStatus,
    SunoSongStatus,
)
from src.core.product_registry import SYNTHARA_CONFIG
from src.db.models.external_account import ExternalAccountLink
from src.db.models.studio import StudioSunoGeneration, StudioSunoSong, StudioTrack
from src.db.repositories.studio_suno import StudioSunoRepository
from src.studio.constraints import MAX_SUNO_SONGS_PER_TRACK
from src.studio.documents import (
    LyricLine,
    LyricsDocument,
    LyricsSection,
    PlanSection,
    StyleSpec,
    SunoControls,
    SunoPlanOptions,
)
from src.studio.errors import SunoGenerationInProgress
from src.studio.services.artist import ArtistService
from src.studio.services.export import ExportService
from src.studio.services.track import TrackService
from tests.library_holds_support import build_app, make_holds
from tests.suno_generation_support import (
    AVOID_SENTINEL,
    HOST,
    LYRIC_SENTINEL,
    PRODUCT,
    SENTINELS,
    STYLE_SENTINEL,
    GenerationWorld,
    auth,
    make_lyrics_document,
    make_plan_document,
    switched_on,
)
from tests.suno_support import GRANTED_SCOPES
from tests.track_audio_support import Racer

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from src.db.models.user import User
    from tests.library_holds_support import HoldWorld


@pytest.fixture(autouse=True)
def _generation_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.api.security.studio.get_settings", switched_on)


@pytest.fixture
def world(hold_world: HoldWorld) -> GenerationWorld:
    return GenerationWorld(hold_world, suno_generations_active_per_user=100)


async def _payload_of(world: GenerationWorld, generation_id: str) -> dict[str, Any]:
    return dict((await world.generation(UUID(generation_id))).payload)


async def _rendered(world: GenerationWorld, user: User, track_id: UUID, **pair: Any) -> Any:
    async with world.sessions() as session:
        return await ExportService(session).render_suno(track_id, user.id, PRODUCT, **pair)


# ---------------------------------------------------------------------------
# the frozen payload (SG-2, SG-10)
# ---------------------------------------------------------------------------


async def test_a_submit_queues_the_renderers_fields_and_calls_nothing(
    world: GenerationWorld,
) -> None:
    user = await world.user()
    setup = await world.song_track(user, artist_tags=("breathy vocals",), artist_avoid=("edm",))

    async with world.client() as client:
        response = await world.submit(client, user, setup.track_id, model="v6")

    assert response.status_code == 202, response.text
    body = response.json()
    assert (body["status"], body["songs"], body["error_code"], body["detail"]) == (
        "queued",
        [],
        None,
        None,
    )
    assert (body["plan_version_id"], body["lyrics_version_id"]) == (
        str(setup.plan_id),
        str(setup.lyrics_id),
    )
    assert (body["model"], body["voice_id"], body["voice_source"]) == ("v6", None, "none")
    export = await _rendered(world, user, setup.track_id)
    payload = await _payload_of(world, body["id"])
    assert payload == {
        "instrumental": False,
        "title": export.title,
        "style": export.style,
        "negative_style": export.exclude,
        "lyrics": export.lyrics,
        "model": "v6",
    }
    assert "breathy vocals" in payload["style"]
    assert "edm" in payload["negative_style"]
    assert "92 BPM" in payload["style"]
    assert world.suno.calls == []  # the request never calls Suno
    assert await world.ledger(user) == ["suno_generation"]
    for private in SENTINELS:  # none of what is sent comes back
        assert private not in response.text, private


async def test_controls_are_explicit_and_echoed_without_plan_fallback(
    world: GenerationWorld,
) -> None:
    user = await world.user()
    setup = await world.track(user)
    plan, verse, chorus = make_plan_document()
    plan = msgspec.structs.replace(
        plan,
        suno=SunoPlanOptions(
            model="v6",
            controls=SunoControls(weirdness=0.99, style_influence=0.98, variety=4),
        ),
    )
    plan_id = await world.plan(user, setup.track_id, plan)
    await world.lyrics(user, setup.track_id, make_lyrics_document(verse, chorus), plan_id)

    async with world.client() as client:
        omitted = await world.submit(client, user, setup.track_id)
        explicit_empty = await world.submit(client, user, setup.track_id, controls={})
        explicit = await world.submit(
            client,
            user,
            setup.track_id,
            controls={"weirdness": 0.6300000001, "style_influence": 0.89, "variety": 2},
        )

    assert omitted.status_code == explicit_empty.status_code == explicit.status_code == 202
    assert omitted.json()["controls"] is None
    assert explicit_empty.json()["controls"] is None
    assert explicit.json()["controls"] == {
        "weirdness": 0.63,
        "style_influence": 0.89,
        "variety": 2,
    }
    assert (await _payload_of(world, omitted.json()["id"])).get("controls") is None
    assert (await _payload_of(world, explicit_empty.json()["id"])).get("controls") is None
    assert (await _payload_of(world, explicit.json()["id"]))["controls"] == {
        "weirdness": 0.63,
        "style_influence": 0.89,
        "variety": 2,
    }


async def test_the_pair_follows_the_exports_rules(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    other_plan, verse, chorus = make_plan_document(title="Second")
    other_plan_id = await world.plan(user, setup.track_id, other_plan, make_current=False)
    other_lyrics_id = await world.lyrics(
        user,
        setup.track_id,
        make_lyrics_document(verse, chorus, lines=["another line"]),
        other_plan_id,
        make_current=False,
    )

    async with world.client() as client:
        response = await world.submit(
            client,
            user,
            setup.track_id,
            plan_version_id=str(other_plan_id),
            lyrics_version_id=str(other_lyrics_id),
        )

    assert response.status_code == 202, response.text
    assert response.json()["plan_version_id"] == str(other_plan_id)
    assert response.json()["lyrics_version_id"] == str(other_lyrics_id)
    payload = await _payload_of(world, response.json()["id"])
    assert "another line" in payload["lyrics"]
    assert LYRIC_SENTINEL not in payload["lyrics"]


async def test_styles_to_avoid_are_dropped_without_styles(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.track(user, artist=False)
    plan, verse, chorus = make_plan_document(
        tempo_bpm=None, global_style=StyleSpec(avoid=(AVOID_SENTINEL,))
    )
    plan_id = await world.plan(user, setup.track_id, plan)
    await world.lyrics(user, setup.track_id, make_lyrics_document(verse, chorus), plan_id)

    async with world.client() as client:
        response = await world.submit(client, user, setup.track_id)

    assert response.status_code == 202, response.text
    payload = await _payload_of(world, response.json()["id"])
    assert "style" not in payload
    assert "negative_style" not in payload


@pytest.mark.parametrize("body", [{}, {"voice_id": None}], ids=["voice-omitted", "voice-null"])
async def test_an_instrumental_plan_sends_no_lyrics(
    world: GenerationWorld, body: dict[str, Any]
) -> None:
    user = await world.user()
    setup = await world.track(user, voice="artist-voice")
    plan, _, _ = make_plan_document(instrumental=True)
    await world.plan(user, setup.track_id, plan)

    async with world.client() as client:
        response = await world.submit(client, user, setup.track_id, **body)

    assert response.status_code == 202, response.text
    payload = await _payload_of(world, response.json()["id"])
    assert payload["instrumental"] is True
    assert "lyrics" not in payload
    # the artist's voice would make Suno sing: an instrumental takes none
    assert "voice_id" not in payload
    assert "vocal_gender" not in payload
    assert response.json()["voice_source"] == "none"


async def test_an_instrumental_plan_may_send_controls(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.track(user, voice="artist-voice")
    plan, _, _ = make_plan_document(instrumental=True)
    await world.plan(user, setup.track_id, plan)

    async with world.client() as client:
        response = await world.submit(
            client, user, setup.track_id, controls={"weirdness": 0.63, "variety": 1}
        )

    assert response.status_code == 202, response.text
    assert response.json()["controls"] == {
        "weirdness": 0.63,
        "style_influence": None,
        "variety": 1,
    }


@pytest.mark.parametrize(
    ("artist_voice", "body", "sent", "source"),
    [
        ("artist-voice", {}, "artist-voice", "artist"),
        (None, {}, None, "none"),
        ("artist-voice", {"voice_id": None}, None, "none"),
        ("artist-voice", {"voice_id": "chosen-voice"}, "chosen-voice", "request"),
        (None, {"voice_id": "chosen-voice"}, "chosen-voice", "request"),
        ("artist-voice", {"voice_id": None, "vocal_gender": "female"}, None, "none"),
    ],
    ids=["artist-default", "no-default", "null", "explicit", "explicit-no-default", "gender"],
)
async def test_the_voice_follows_the_request_then_the_artist(
    world: GenerationWorld,
    artist_voice: str | None,
    body: dict[str, Any],
    sent: str | None,
    source: str,
) -> None:
    user = await world.user()
    setup = await world.song_track(user, voice=artist_voice)

    async with world.client() as client:
        response = await world.submit(client, user, setup.track_id, **body)

    assert response.status_code == 202, response.text
    assert (response.json()["voice_id"], response.json()["voice_source"]) == (sent, source)
    payload = await _payload_of(world, response.json()["id"])
    assert payload.get("voice_id") == sent
    assert payload.get("vocal_gender") == body.get("vocal_gender")


async def test_a_later_voice_change_does_not_change_what_was_accepted(
    world: GenerationWorld,
) -> None:
    user = await world.user()
    setup = await world.song_track(user, voice="first-voice")
    generation_id = await world.submit_directly(user, setup.track_id)
    assert setup.artist_id is not None
    async with world.sessions() as session:
        await ArtistService(session).patch(
            setup.artist_id, user.id, PRODUCT, ArtistPatch(suno_voice_id="second-voice")
        )
        await session.commit()

    assert (await world.generation(generation_id)).payload["voice_id"] == "first-voice"


@pytest.mark.parametrize(
    ("artist_voice", "body", "code"),
    [
        ("artist-voice", {"vocal_gender": "male"}, "suno_voice_and_vocal_gender"),
        (None, {"vocal_gender": "male", "voice_id": "v-1"}, "suno_voice_and_vocal_gender"),
    ],
    ids=["artist-voice", "named-voice"],
)
async def test_a_voice_and_a_vocal_gender_together_are_refused(
    world: GenerationWorld, artist_voice: str | None, body: dict[str, Any], code: str
) -> None:
    user = await world.user()
    setup = await world.song_track(user, voice=artist_voice)

    async with world.client() as client:
        response = await world.submit(client, user, setup.track_id, **body)

    assert (response.status_code, response.json()["error"]) == (422, code)
    assert await world.generations(user) == []
    assert await world.ledger(user) == []


@pytest.mark.parametrize(
    ("artist_voice", "body", "field"),
    [
        (None, {"voice_id": "v-1"}, "voice_id"),
        (None, {"vocal_gender": "female"}, "vocal_gender"),
        # the artist's voice is not applied to an instrumental: this is about the gender alone
        ("artist-voice", {"vocal_gender": "male"}, "vocal_gender"),
        ("artist-voice", {"voice_id": None, "vocal_gender": "male"}, "vocal_gender"),
        (None, {"voice_id": "v-1", "vocal_gender": "male"}, "voice_id"),
    ],
    ids=["voice", "gender", "gender-artist-voice", "gender-null-voice", "both"],
)
async def test_vocals_asked_of_an_instrumental_are_refused(
    world: GenerationWorld, artist_voice: str | None, body: dict[str, Any], field: str
) -> None:
    user = await world.user()
    setup = await world.track(user, voice=artist_voice)
    plan, _, _ = make_plan_document(instrumental=True)
    await world.plan(user, setup.track_id, plan)

    async with world.client() as client:
        response = await world.submit(client, user, setup.track_id, **body)

    assert (response.status_code, response.json()["error"]) == (422, "suno_vocals_on_instrumental")
    assert response.json()["detail"] == {"field": field}
    assert await world.generations(user) == []
    assert await world.ledger(user) == []


async def test_every_over_limit_field_is_named(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.track(user, artist=False)
    long_tags = tuple(f"{index:02d}-{'x' * 56}" for index in range(30))  # 30 x 60 > 1000
    plan, _, _ = make_plan_document(
        global_style=StyleSpec(tags=long_tags, avoid=tuple(f"y{t}" for t in long_tags[:20])),
        sections=tuple(
            PlanSection(id=section_id, kind=StudioSectionKind.VERSE)
            for section_id in (uuid4(), uuid4(), uuid4(), uuid4())
        ),
    )
    plan_id = await world.plan(user, setup.track_id, plan)
    lyrics = LyricsDocument(
        language="en",
        sections=tuple(
            LyricsSection(
                section_id=section.id,
                lines=tuple(LyricLine(text="z" * 290) for _ in range(6)),
            )
            for section in plan.sections
        ),
    )
    await world.lyrics(user, setup.track_id, lyrics, plan_id)

    async with world.client() as client:
        response = await world.submit(client, user, setup.track_id)

    assert (response.status_code, response.json()["error"]) == (422, "suno_fields_over_limit")
    assert response.json()["detail"] == {"fields": ["style", "exclude", "lyrics"]}
    assert await world.generations(user) == []


async def test_a_sung_song_needs_lyric_lines_not_just_headers(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.track(user)
    plan, _, _ = make_plan_document()
    plan_id = await world.plan(user, setup.track_id, plan)  # sections, but no lyrics

    async with world.client() as client:
        without = await world.submit(client, user, setup.track_id)
        explicit = await world.submit(client, user, setup.track_id, plan_version_id=str(plan_id))

    for response in (without, explicit):
        assert (response.status_code, response.json()["error"]) == (422, "suno_lyrics_required")
    assert await world.generations(user) == []


@pytest.mark.parametrize(
    ("case", "status", "code", "detail"),
    [
        ("not-connected", 409, "suno_not_connected", None),
        ("reauth", 409, "suno_reauth_required", None),
        ("no-spend", 409, "suno_scope_required", {"scope": "credits:spend"}),
    ],
)
async def test_the_link_must_work_and_allow_spending(
    world: GenerationWorld, case: str, status: int, code: str, detail: object
) -> None:
    user = await world.user(linked=case != "not-connected", spend=case != "no-spend")
    setup = await world.song_track(user)
    if case == "reauth":
        async with world.sessions() as session, session.begin():
            await session.execute(
                update(ExternalAccountLink)
                .where(ExternalAccountLink.user_id == user.id)
                .values(status=ExternalLinkStatus.REAUTH_REQUIRED.value)
            )

    async with world.client() as client:
        response = await world.submit(client, user, setup.track_id)

    assert (response.status_code, response.json()["error"]) == (status, code)
    assert response.json()["detail"] == detail
    assert await world.generations(user) == []
    assert world.suno.calls == []


@pytest.mark.parametrize(
    ("plan", "code", "status"),
    [("none", "plan_required", 409), ("foreign", "not_found", 404)],
)
async def test_the_renderers_refusals_are_passed_on(
    world: GenerationWorld, plan: str, code: str, status: int
) -> None:
    user = await world.user()
    setup = await world.track(user)
    body = {}
    if plan == "foreign":
        other = await world.song_track(await world.user())
        body = {"plan_version_id": str(other.plan_id)}

    async with world.client() as client:
        response = await world.submit(client, user, setup.track_id, **body)

    assert (response.status_code, response.json()["error"]) == (status, code)


async def test_another_users_track_is_not_found(world: GenerationWorld) -> None:
    owner, other = await world.user(), await world.user()
    setup = await world.song_track(owner)

    async with world.client() as client:
        response = await world.submit(client, other, setup.track_id)

    assert response.status_code == 404
    assert await world.generations(other) == []


@pytest.mark.parametrize(
    "body",
    [
        {"model": "V6 Mini"},
        {"model": "a" * 33},
        {"voice_id": "voice id"},
        {"voice_id": "v" * 65},
        {"vocal_gender": "neutral"},
        {"description": "simple mode"},
    ],
    ids=["model-case", "model-long", "voice-space", "voice-long", "gender", "unknown-field"],
)
async def test_the_body_is_validated(world: GenerationWorld, body: dict[str, Any]) -> None:
    user = await world.user()
    setup = await world.song_track(user)

    async with world.client() as client:
        response = await world.submit(client, user, setup.track_id, **body)

    assert response.status_code == 400, response.text
    assert await world.generations(user) == []


# ---------------------------------------------------------------------------
# idempotency
# ---------------------------------------------------------------------------


async def test_a_replay_answers_the_same_generation_and_writes_nothing(
    world: GenerationWorld,
) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    key = uuid4().hex

    async with world.client() as client:
        first = await world.submit(client, user, setup.track_id, key=key)
        published = len(world.bus.published)
        again = await world.submit(client, user, setup.track_id, key=key)

    assert (first.status_code, again.status_code) == (202, 200)
    assert again.json() == first.json()
    assert len(await world.generations(user)) == 1
    assert await world.ledger(user) == ["suno_generation"]
    assert len(world.bus.published) == published  # a replay announces nothing


async def _lose_the_link(world: GenerationWorld, user: User, loss: str) -> None:
    mine = ExternalAccountLink.user_id == user.id
    async with world.sessions() as session, session.begin():
        if loss == "disconnected":
            await session.execute(delete(ExternalAccountLink).where(mine))
            return
        values = (
            {"scopes": GRANTED_SCOPES}
            if loss == "spend-withdrawn"
            else {"status": ExternalLinkStatus.REAUTH_REQUIRED.value}
        )
        await session.execute(update(ExternalAccountLink).where(mine).values(**values))


@pytest.mark.parametrize(
    ("loss", "code"),
    [
        ("disconnected", "suno_not_connected"),
        ("spend-withdrawn", "suno_scope_required"),
        ("reauth-required", "suno_reauth_required"),
    ],
)
async def test_a_replay_is_answered_whatever_became_of_the_link(
    world: GenerationWorld, loss: str, code: str
) -> None:
    """A replay writes nothing and calls no one, so no refusal applies to it: a client that lost
    its ``202`` must learn that the generation exists."""
    user = await world.user()
    setup = await world.song_track(user)
    key = uuid4().hex

    async with world.client() as client:
        first = await world.submit(client, user, setup.track_id, key=key)
        await _lose_the_link(world, user, loss)
        published = len(world.bus.published)
        again = await world.submit(client, user, setup.track_id, key=key)
        other_body = await world.submit(client, user, setup.track_id, key=key, model="v6")
        new_key = await world.submit(client, user, setup.track_id)

    assert (first.status_code, again.status_code) == (202, 200), again.text
    assert again.json() == first.json()
    # the key is looked at first for a conflicting body too; only a new submit needs the link
    assert (other_body.status_code, other_body.json()["error"]) == (409, "idempotency_conflict")
    assert (new_key.status_code, new_key.json()["error"]) == (409, code)
    assert len(await world.generations(user)) == 1
    assert await world.ledger(user) == ["suno_generation"]
    assert len(world.bus.published) == published
    assert world.suno.calls == []


@pytest.mark.parametrize(
    "body",
    [{"model": "v6"}, {"voice_id": None}],
    ids=["another-model", "null-voice-is-not-omitted"],
)
async def test_the_same_key_with_another_body_conflicts(
    world: GenerationWorld, body: dict[str, Any]
) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    key = uuid4().hex

    async with world.client() as client:
        await world.submit(client, user, setup.track_id, key=key)
        conflict = await world.submit(client, user, setup.track_id, key=key, **body)

    assert (conflict.status_code, conflict.json()["error"]) == (409, "idempotency_conflict")
    assert len(await world.generations(user)) == 1


async def test_the_same_key_on_another_track_conflicts(world: GenerationWorld) -> None:
    user = await world.user()
    first, second = await world.song_track(user), await world.song_track(user)
    key = uuid4().hex
    await world.submit_directly(user, first.track_id, key=key)

    async with world.client() as client:
        response = await world.submit(client, user, second.track_id, key=key)

    assert (response.status_code, response.json()["error"]) == (409, "idempotency_conflict")


@pytest.mark.parametrize("key", [None, "", "   ", "k" * 129])
async def test_a_usable_idempotency_key_is_required(
    world: GenerationWorld, key: str | None
) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    headers = auth(user) if key is None else {**auth(user), "Idempotency-Key": key}

    async with world.client() as client:
        response = await client.post(
            f"/v1/studio/tracks/{setup.track_id}/suno-generations", json={}, headers=headers
        )

    assert (response.status_code, response.json()["error"]) == (400, "idempotency_key_required")


async def test_concurrent_duplicates_make_one_generation(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    key = uuid4().hex

    first, second = await asyncio.gather(
        world.submit_directly(user, setup.track_id, key=key),
        world.submit_directly(user, setup.track_id, key=key),
    )

    assert first == second
    assert len(await world.generations(user)) == 1
    assert await world.ledger(user) == ["suno_generation"]


async def test_a_duplicate_that_slips_past_the_reads_replays_the_row(
    world: GenerationWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unique key is the backstop: should a duplicate pass both replay reads, the insert's
    violation replays the row instead of failing."""
    user = await world.user()
    setup = await world.song_track(user)
    key = uuid4().hex
    original = await world.submit_directly(user, setup.track_id, key=key)
    real = StudioSunoRepository.get_by_key
    misses = {"left": 2}

    async def blind_twice(self: StudioSunoRepository, **kwargs: Any) -> Any:
        if misses["left"]:
            misses["left"] -= 1
            return None
        return await real(self, **kwargs)

    monkeypatch.setattr(StudioSunoRepository, "get_by_key", blind_twice)

    again = await world.submit_directly(user, setup.track_id, key=key)

    assert again == original
    assert len(await world.generations(user)) == 1
    assert await world.ledger(user) == ["suno_generation"]


# ---------------------------------------------------------------------------
# limits (SG-9)
# ---------------------------------------------------------------------------


async def test_the_hourly_limit_counts_the_ledger_and_survives_deletes(
    hold_world: HoldWorld,
) -> None:
    world = GenerationWorld(hold_world, suno_generations_active_per_user=100)
    user = await world.user()
    setup = await world.song_track(user)

    async with world.client() as client:
        accepted = [await world.submit(client, user, setup.track_id) for _ in range(20)]
        refused = await world.submit(client, user, setup.track_id)
        async with world.sessions() as session, session.begin():
            await session.execute(
                text("DELETE FROM studio_suno_generations WHERE user_id = :u"), {"u": user.id}
            )
        after_delete = await world.submit(client, user, setup.track_id)

    assert [r.status_code for r in accepted] == [202] * 20
    for response in (refused, after_delete):
        assert (response.status_code, response.json()["error"]) == (429, "suno_generation_limit")
        assert response.headers["retry-after"] == "3600"


async def test_at_most_three_generations_are_active(hold_world: HoldWorld) -> None:
    world = GenerationWorld(hold_world)  # the default cap: 3
    user = await world.user()
    setup = await world.song_track(user)

    async with world.client() as client:
        first = [await world.submit(client, user, setup.track_id) for _ in range(3)]
        busy = await world.submit(client, user, setup.track_id)
        await world.set_generation(
            UUID(first[0].json()["id"]),
            status="failed",
            error_code="suno_unavailable",
            finished_at=text("now()"),
        )
        room = await world.submit(client, user, setup.track_id)

    assert [r.status_code for r in first] == [202] * 3
    assert (busy.status_code, busy.json()["error"]) == (409, "suno_generation_busy")
    assert room.status_code == 202


async def test_the_song_cap_counts_songs_and_the_songs_queued_generations_will_make(
    world: GenerationWorld,
) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    await world.seed_generation(
        user, setup, songs=(SunoSongStatus.COMPLETE,) * (MAX_SUNO_SONGS_PER_TRACK - 2)
    )

    async with world.client() as client:
        fits = await world.submit(client, user, setup.track_id)  # 98 + 2 = 100
        full = await world.submit(client, user, setup.track_id)  # 98 + 2 queued + 2

    assert fits.status_code == 202, fits.text
    assert (full.status_code, full.json()["error"]) == (409, "suno_song_limit_reached")
    assert full.json()["detail"] == {"limit": MAX_SUNO_SONGS_PER_TRACK}


# ---------------------------------------------------------------------------
# events and logs
# ---------------------------------------------------------------------------


async def test_the_event_follows_the_commit_and_carries_ids_only(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    seen: list[str] = []

    async def read_committed(payload: Any) -> None:
        seen.append((await world.generation(payload.generation_id)).status)

    world.bus.on_publish = read_committed

    async with world.client() as client:
        response = await world.submit(client, user, setup.track_id)

    (published,) = world.bus.published
    payload = published["payload"]
    assert (published["user_id"], published["type"]) == (user.id, "studio.suno_generation.updated")
    assert (str(payload.generation_id), payload.status, payload.revision, payload.songs) == (
        response.json()["id"],
        "queued",
        1,
        [],
    )
    assert seen == ["queued"]  # visible to another session when announced


async def test_no_text_a_generation_sends_reaches_a_log(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.song_track(user, voice="voice-DO-NOT-LOG")

    with capture_logs() as logs:
        async with world.client() as client:
            await world.submit(client, user, setup.track_id)

    rendered = json.dumps(logs, default=str)
    for private in (*SENTINELS, "voice-DO-NOT-LOG", "Harbour"):
        assert private not in rendered, private
    assert [e for e in logs if e["event"] == "suno_generation.accepted"]


# ---------------------------------------------------------------------------
# reads (§7.2, §11.8)
# ---------------------------------------------------------------------------


async def _count_statements(world: GenerationWorld, call: Any) -> tuple[int, Any]:
    statements: list[str] = []
    engine = world.sessions.kw["bind"].sync_engine

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        result = await call()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return len(statements), result


@pytest.mark.parametrize("generations", [1, 6])
async def test_a_page_is_three_statements_whatever_its_size(
    world: GenerationWorld, generations: int
) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    for _ in range(generations):
        await world.seed_generation(user, setup)

    from src.api.services.suno_generation.queries import SunoGenerationQueries

    async def read() -> Any:
        async with world.sessions() as session:
            return await SunoGenerationQueries(session).list_for_track(
                setup.track_id, user.id, PRODUCT, limit=20, cursor=None
            )

    count, page = await _count_statements(world, read)

    assert len(page.items) == generations
    assert all(len(item.songs) == 2 for item in page.items)
    assert count == 3


async def test_the_list_pages_newest_first_by_its_own_cursor(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    created = [await world.seed_generation(user, setup) for _ in range(3)]

    async with world.client() as client:
        url = f"/v1/studio/tracks/{setup.track_id}/suno-generations"
        first = await client.get(url, params={"limit": 2}, headers=auth(user))
        second = await client.get(
            url, params={"limit": 2, "cursor": first.json()["next_cursor"]}, headers=auth(user)
        )
        bad = await client.get(url, params={"cursor": "bm90LWEtY3Vyc29y"}, headers=auth(user))

    newest_first = [str(generation_id) for generation_id, _ in reversed(created)]
    assert [item["id"] for item in first.json()["items"]] == newest_first[:2]
    assert (first.json()["has_more"], second.json()["has_more"]) == (True, False)
    assert [item["id"] for item in second.json()["items"]] == newest_first[2:]
    assert second.json()["next_cursor"] is None
    assert (bad.status_code, bad.json()["error"]) == (400, "invalid_cursor")


async def test_a_generation_shows_its_songs_and_what_was_asked(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    generation_id, song_ids = await world.seed_generation(
        user,
        setup,
        status=SunoGenerationStatus.SUBMITTED,
        songs=(SunoSongStatus.STREAMING, SunoSongStatus.PENDING),
        payload={
            "instrumental": False,
            "lyrics": LYRIC_SENTINEL,
            "style": STYLE_SENTINEL,
            "model": "v6-wild",
            "vocal_gender": "male",
        },
    )
    async with world.sessions() as session, session.begin():
        await session.execute(
            update(StudioSunoSong)
            .where(StudioSunoSong.id == song_ids[0])
            .values(song_url="https://suno.com/song/example")
        )

    async with world.client() as client:
        response = await client.get(
            f"/v1/studio/suno-generations/{generation_id}", headers=auth(user)
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["model"], body["vocal_gender"], body["voice_id"]) == ("v6-wild", "male", None)
    first, second = body["songs"]
    assert (first["id"], first["position"], first["status"]) == (str(song_ids[0]), 0, "streaming")
    assert first["song_url"] == "https://suno.com/song/example"
    assert "stream_url" not in first and "stream_url" not in second
    assert (second["status"], second["song_url"], second["kept_audio_id"]) == (
        "pending",
        None,
        None,
    )
    for private in SENTINELS:
        assert private not in response.text, private


@pytest.mark.parametrize("target", ["generation", "track"])
async def test_reads_never_show_another_users_generations(
    world: GenerationWorld, target: str
) -> None:
    owner, other = await world.user(), await world.user()
    setup = await world.song_track(owner)
    generation_id, _ = await world.seed_generation(owner, setup)
    url = (
        f"/v1/studio/suno-generations/{generation_id}"
        if target == "generation"
        else f"/v1/studio/tracks/{setup.track_id}/suno-generations"
    )

    async with world.client() as client:
        response = await client.get(url, headers=auth(other))

    assert (response.status_code, response.json()["error"]) == (404, "not_found")


async def test_a_track_without_generations_is_an_empty_page(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.track(user)

    async with world.client() as client:
        response = await client.get(
            f"/v1/studio/tracks/{setup.track_id}/suno-generations", headers=auth(user)
        )

    assert response.json() == {"items": [], "limit": 20, "has_more": False, "next_cursor": None}


async def test_deleting_the_pinned_versions_leaves_the_generation(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    generation_id = await world.submit_directly(user, setup.track_id)
    payload_before = (await world.generation(generation_id)).payload
    async with world.sessions() as session, session.begin():
        await session.execute(
            update(StudioTrack)
            .where(StudioTrack.id == setup.track_id)
            .values(current_plan_version_id=None, current_lyrics_version_id=None)
        )
        await session.execute(
            text("DELETE FROM studio_document_versions WHERE id = :id"), {"id": setup.lyrics_id}
        )

    async with world.client() as client:
        response = await client.get(
            f"/v1/studio/suno-generations/{generation_id}", headers=auth(user)
        )

    assert (response.json()["plan_version_id"], response.json()["lyrics_version_id"]) == (
        str(setup.plan_id),
        None,
    )
    assert (await world.generation(generation_id)).payload == payload_before  # SG-10


# ---------------------------------------------------------------------------
# dismiss (§7.2, §11.6)
# ---------------------------------------------------------------------------


async def _dismiss(world: GenerationWorld, user: User, song_id: UUID) -> Any:
    async with world.client() as client:
        return await client.delete(f"/v1/studio/suno-songs/{song_id}", headers=auth(user))


async def _exists(world: GenerationWorld, model: Any, row_id: UUID) -> bool:
    async with world.sessions() as session:
        return (
            await session.execute(select(model.id).where(model.id == row_id))
        ).scalar_one_or_none() is not None


async def test_dismissing_the_last_song_removes_the_finished_generation(
    world: GenerationWorld,
) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    generation_id, (first, second) = await world.seed_generation(user, setup)

    one = await _dismiss(world, user, first)
    assert one.status_code == 204
    assert await _exists(world, StudioSunoGeneration, generation_id)
    two = await _dismiss(world, user, second)

    assert two.status_code == 204
    assert not await _exists(world, StudioSunoGeneration, generation_id)
    assert not await _exists(world, StudioSunoSong, second)


@pytest.mark.parametrize("status", [SunoGenerationStatus.QUEUED, SunoGenerationStatus.SUBMITTED])
async def test_a_song_of_an_active_generation_cannot_be_dismissed(
    world: GenerationWorld, status: SunoGenerationStatus
) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    _, (song, _) = await world.seed_generation(
        user, setup, status=status, songs=(SunoSongStatus.PENDING, SunoSongStatus.PENDING)
    )

    response = await _dismiss(world, user, song)

    assert (response.status_code, response.json()["error"]) == (409, "suno_song_pending")
    assert await _exists(world, StudioSunoSong, song)


async def test_a_failed_generations_songs_can_be_dismissed(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    _, (song, _) = await world.seed_generation(
        user, setup, status=SunoGenerationStatus.FAILED, songs=(SunoSongStatus.STREAMING,) * 2
    )

    assert (await _dismiss(world, user, song)).status_code == 204


async def test_another_users_song_cannot_be_dismissed(world: GenerationWorld) -> None:
    owner, other = await world.user(), await world.user()
    setup = await world.song_track(owner)
    _, (song, _) = await world.seed_generation(owner, setup)

    response = await _dismiss(world, other, song)

    assert (response.status_code, response.json()["error"]) == (404, "not_found")
    assert await _exists(world, StudioSunoSong, song)


async def test_two_dismisses_of_the_last_two_songs_leave_nothing_behind(
    world: GenerationWorld,
) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    generation_id, songs = await world.seed_generation(user, setup)

    async def dismiss(song_id: UUID) -> None:
        async with world.sessions() as session:
            await world.generation_service(session).dismiss(
                song_id, user_id=user.id, product_id=PRODUCT
            )
            await session.commit()

    await asyncio.gather(*(dismiss(song) for song in songs))

    assert not await _exists(world, StudioSunoGeneration, generation_id)


# ---------------------------------------------------------------------------
# deleting the track: not while Suno may still be making its songs
# ---------------------------------------------------------------------------


async def _delete_track(session: AsyncSession, user: User, track_id: UUID) -> None:
    await TrackService(session, make_holds(session)).delete(track_id, user.id, PRODUCT)


async def _delete_and_commit(world: GenerationWorld, user: User, track_id: UUID) -> None:
    async with world.sessions() as session:
        await _delete_track(session, user, track_id)
        await session.commit()


@pytest.mark.parametrize(
    ("status", "songs"),
    [
        (SunoGenerationStatus.QUEUED, ()),
        (SunoGenerationStatus.SUBMITTED, (SunoSongStatus.PENDING, SunoSongStatus.PENDING)),
    ],
    ids=["queued", "submitted"],
)
async def test_a_track_with_a_generation_in_flight_cannot_be_deleted(
    world: GenerationWorld, status: SunoGenerationStatus, songs: tuple[SunoSongStatus, ...]
) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    generation_id, song_ids = await world.seed_generation(user, setup, status=status, songs=songs)

    with pytest.raises(SunoGenerationInProgress):
        await _delete_and_commit(world, user, setup.track_id)

    assert await _exists(world, StudioTrack, setup.track_id)
    assert (await world.generation(generation_id)).status == status.value
    assert [song.id for song in await world.songs(generation_id)] == song_ids


@pytest.mark.parametrize("status", [SunoGenerationStatus.SUCCEEDED, SunoGenerationStatus.FAILED])
async def test_a_finished_generations_songs_go_with_the_track(
    world: GenerationWorld, status: SunoGenerationStatus
) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    generation_id, song_ids = await world.seed_generation(user, setup, status=status)

    await _delete_and_commit(world, user, setup.track_id)

    assert not await _exists(world, StudioTrack, setup.track_id)
    assert not await _exists(world, StudioSunoGeneration, generation_id)
    for song_id in song_ids:
        assert not await _exists(world, StudioSunoSong, song_id)


async def test_a_delete_waits_for_a_submit_in_progress_and_then_sees_its_generation(
    world: GenerationWorld, hold_world: HoldWorld, db_engine: AsyncEngine
) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    racer = Racer(hold_world, lambda session: _delete_track(session, user, setup.track_id))

    try:
        async with world.sessions() as submitting:
            # Inserted but not committed: the submit still holds the track lock.
            write = await world.generation_service(submitting).submit(
                setup.track_id,
                SunoGenerationCreate(),
                idempotency_key=uuid4().hex,
                user_id=user.id,
                product_id=PRODUCT,
            )
            await racer.start()
            await racer.blocked(db_engine)
            await submitting.commit()
    finally:
        # After the holder's block, so a failure above never leaves the delete waiting on it.
        outcome = await racer.outcome() if racer.task is not None else None

    assert isinstance(outcome, SunoGenerationInProgress)
    assert await _exists(world, StudioTrack, setup.track_id)
    assert [row.id for row in await world.generations(user)] == [write.out.id]


async def test_the_delete_route_answers_suno_generation_in_progress(
    world: GenerationWorld,
) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    await world.submit_directly(user, setup.track_id)
    app = build_app(world.sessions, [StudioTrackController], config=SYNTHARA_CONFIG)

    async with AsyncTestClient(app=app, base_url=HOST) as client:
        response = await client.delete(f"/v1/studio/tracks/{setup.track_id}", headers=auth(user))

    assert response.status_code == 409, response.text
    body = response.json()
    assert (body["error"], body["message"], body["detail"]) == (
        "suno_generation_in_progress",
        "The track has a Suno generation in progress.",
        None,
    )
    assert await _exists(world, StudioTrack, setup.track_id)


def test_an_omitted_voice_and_a_null_voice_are_different_requests() -> None:
    import msgspec

    omitted = msgspec.json.encode(SunoGenerationCreate())
    null = msgspec.json.encode(SunoGenerationCreate(voice_id=None))

    assert b"voice_id" not in omitted
    assert b'"voice_id":null' in null
