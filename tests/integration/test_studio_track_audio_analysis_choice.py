"""C11: choosing which analysis of an audio version consumers use (S4-BTa, BT-19).

Over HTTP with the real controllers, guards and handlers; ``read_audio_analysis`` is the one
reader every consumer goes through.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from litestar.di import Provide
from litestar.testing import AsyncTestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: TC002 - Litestar reads the hint at runtime

from src.api.routes.studio_audio_analysis import StudioAudioAnalysesController
from src.api.routes.studio_track_audio import StudioTrackAudioController
from src.api.services.audio_analysis.request import (
    AudioAnalysisRequestService,  # noqa: TC001 - Litestar reads the hint at runtime
)
from src.core.audio_analysis import AudioAnalysis, AudioBeat
from src.core.enums import AudioAnalysisSource
from src.db.repositories.library_audio_analysis import LibraryAudioAnalysisRepository
from src.db.repositories.studio_audio_analysis import read_audio_analysis
from tests.audio_analysis_support import PRODUCT, AnalysisWorld, Song
from tests.library_holds_support import bearer, build_app

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from uuid import UUID

    from litestar import Litestar

    from src.db.models.user import User

SUNO = AudioAnalysisSource.SUNO
APEX = AudioAnalysisSource.APEX


def _analysis(bpm: float, *, partial: bool = False) -> AudioAnalysis:
    return AudioAnalysis(
        bpm=bpm,
        time_signature=4,
        key=None,
        beats=(AudioBeat(t_ms=500, bar=1), AudioBeat(t_ms=1000, bar=2)),
        sections=(),
        dropped_beats=0,
        dropped_sections=0,
        partial=partial,
    )


@pytest.fixture
def flags(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The studio is on; ``AUDIO_ANALYSIS_ENABLED`` is off unless a test turns it on."""
    settings = SimpleNamespace(studio_enabled=True, audio_analysis_active=False)
    monkeypatch.setattr("src.api.security.studio.get_settings", lambda: settings)
    return settings


@pytest_asyncio.fixture
async def client(
    analysis_world: AnalysisWorld, flags: SimpleNamespace
) -> AsyncGenerator[AsyncTestClient[Litestar]]:
    assert flags.studio_enabled

    def provide_service(session: AsyncSession) -> AudioAnalysisRequestService:
        return analysis_world.requests(session)

    app = build_app(
        analysis_world.factory,
        [StudioTrackAudioController, StudioAudioAnalysesController],
        extra_dependencies={
            "audio_analysis_request_service": Provide(provide_service, sync_to_thread=False)
        },
    )
    async with AsyncTestClient(app=app) as test_client:
        yield test_client


async def _store(
    world: AnalysisWorld,
    song: Song,
    source: AudioAnalysisSource,
    *,
    bpm: float,
    partial: bool = False,
) -> None:
    async with world.factory() as session:
        await LibraryAudioAnalysisRepository(session).upsert(
            song.asset,
            source,
            _analysis(bpm, partial=partial),
            analyzer="test/v1+key/test" if source is APEX else None,
        )
        await session.commit()


async def _patch(
    client: AsyncTestClient[Litestar], user: User, audio_id: UUID, body: dict[str, Any]
) -> Any:
    return await client.patch(
        f"/v1/studio/audio/{audio_id}", headers=bearer(user.id, product=PRODUCT), json=body
    )


async def _get(client: AsyncTestClient[Litestar], user: User, audio_id: UUID) -> dict[str, Any]:
    response = await client.get(
        f"/v1/studio/audio/{audio_id}", headers=bearer(user.id, product=PRODUCT)
    )
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


async def _effective(world: AnalysisWorld, song: Song) -> tuple[bool, str | None, float | None]:
    """What ``read_audio_analysis`` gives: (owned, source, bpm)."""
    async with world.factory() as session:
        owned, row = await read_audio_analysis(
            session, song.audio_id, song.user.id, song.user.product_id
        )
    return owned, (row.source if row else None), (float(row.bpm) if row and row.bpm else None)


class TestChoosing:
    async def test_a_source_without_an_analysis_cannot_be_chosen(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        song = await analysis_world.song()
        await _store(analysis_world, song, SUNO, bpm=90.0)

        refused = await _patch(client, song.user, song.audio_id, {"analysis_source": "apex"})

        assert refused.status_code == 422
        assert refused.json()["error"] == "analysis_not_found"
        assert (await _get(client, song.user, song.audio_id))["analysis_source"] is None

    async def test_a_version_with_no_analysis_at_all_cannot_choose_either(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        song = await analysis_world.song()

        for source in ("suno", "apex"):
            refused = await _patch(client, song.user, song.audio_id, {"analysis_source": source})
            assert (refused.status_code, refused.json()["error"]) == (422, "analysis_not_found")

    @pytest.mark.parametrize("analysis_active", [False, True])
    async def test_a_source_that_has_an_analysis_is_saved_and_shown(
        self,
        analysis_world: AnalysisWorld,
        client: AsyncTestClient[Litestar],
        flags: SimpleNamespace,
        analysis_active: bool,
    ) -> None:
        # Choosing needs only the studio: the switch for running the analyzer is irrelevant.
        flags.audio_analysis_active = analysis_active
        song = await analysis_world.song()
        await _store(analysis_world, song, APEX, bpm=120.0)

        chosen = await _patch(client, song.user, song.audio_id, {"analysis_source": "apex"})

        assert chosen.status_code == 200, chosen.text
        assert chosen.json()["analysis_source"] == "apex"
        assert (await _get(client, song.user, song.audio_id))["analysis_source"] == "apex"

    async def test_null_returns_to_automatic_and_an_omitted_field_keeps_the_choice(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        song = await analysis_world.song()
        await _store(analysis_world, song, SUNO, bpm=90.0)
        await _store(analysis_world, song, APEX, bpm=120.0)
        await _patch(client, song.user, song.audio_id, {"analysis_source": "apex"})

        relabelled = await _patch(client, song.user, song.audio_id, {"label": "Demo"})
        assert relabelled.status_code == 200
        assert relabelled.json()["analysis_source"] == "apex"

        cleared = await _patch(client, song.user, song.audio_id, {"analysis_source": None})
        assert cleared.status_code == 200
        assert cleared.json()["analysis_source"] is None
        assert (await _get(client, song.user, song.audio_id))["analysis_source"] is None

    async def test_an_unknown_source_is_a_validation_error(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        song = await analysis_world.song()

        refused = await _patch(client, song.user, song.audio_id, {"analysis_source": "both"})

        assert refused.status_code == 400

    async def test_another_users_version_is_not_found(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        song = await analysis_world.song()
        await _store(analysis_world, song, APEX, bpm=120.0)
        stranger = await analysis_world.world.user(product_id=PRODUCT)

        refused = await _patch(client, stranger, song.audio_id, {"analysis_source": "apex"})

        assert refused.status_code == 404
        assert (await _get(client, song.user, song.audio_id))["analysis_source"] is None

    async def test_the_choice_belongs_to_the_audio_version_not_to_the_file(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        world = analysis_world
        song = await world.song()
        other_audio = await world.another_audio_of(song)  # a second version of the same file
        await _store(world, song, APEX, bpm=120.0)

        await _patch(client, song.user, song.audio_id, {"analysis_source": "apex"})

        assert (await _get(client, song.user, song.audio_id))["analysis_source"] == "apex"
        assert (await _get(client, song.user, other_audio))["analysis_source"] is None


class TestReading:
    """``read_audio_analysis`` is the one reader; a chosen source is the only candidate."""

    async def test_automatic_prefers_a_complete_analysis_then_suno(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        both_complete = await world.song()
        await _store(world, both_complete, SUNO, bpm=90.0)
        await _store(world, both_complete, APEX, bpm=120.0)
        suno_partial = await world.song()
        await _store(world, suno_partial, SUNO, bpm=90.0, partial=True)
        await _store(world, suno_partial, APEX, bpm=120.0)
        apex_partial = await world.song()
        await _store(world, apex_partial, SUNO, bpm=90.0)
        await _store(world, apex_partial, APEX, bpm=120.0, partial=True)
        only_apex = await world.song()
        await _store(world, only_apex, APEX, bpm=120.0)
        nothing = await world.song()

        assert await _effective(world, both_complete) == (True, "suno", 90.0)
        assert await _effective(world, suno_partial) == (True, "apex", 120.0)
        assert await _effective(world, apex_partial) == (True, "suno", 90.0)
        assert await _effective(world, only_apex) == (True, "apex", 120.0)
        assert await _effective(world, nothing) == (True, None, None)

    async def test_a_chosen_source_is_the_only_one_read_even_when_the_other_is_complete(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        world = analysis_world
        song = await world.song()
        await _store(world, song, SUNO, bpm=90.0, partial=True)
        await _store(world, song, APEX, bpm=120.0)
        assert await _effective(world, song) == (True, "apex", 120.0)  # automatic

        await _patch(client, song.user, song.audio_id, {"analysis_source": "apex"})
        assert await _effective(world, song) == (True, "apex", 120.0)

        await _patch(client, song.user, song.audio_id, {"analysis_source": "suno"})
        assert await _effective(world, song) == (True, "suno", 90.0)

        await _patch(client, song.user, song.audio_id, {"analysis_source": None})
        assert await _effective(world, song) == (True, "apex", 120.0)

    async def test_a_chosen_source_that_went_away_does_not_fall_back_to_the_other(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        world = analysis_world
        song = await world.song()
        await _store(world, song, SUNO, bpm=90.0)
        await _store(world, song, APEX, bpm=120.0)
        await _patch(client, song.user, song.audio_id, {"analysis_source": "apex"})

        await world.sql(
            "DELETE FROM library_audio_analyses WHERE source = 'apex' AND upload_id = :asset",
            asset=song.upload.id,
        )

        assert await _effective(world, song) == (True, None, None)
        listed = await client.get(
            f"/v1/studio/audio/{song.audio_id}/analyses",
            headers=bearer(song.user.id, product=PRODUCT),
        )
        assert listed.status_code == 200
        body = listed.json()
        assert body["selected_source"] == "apex"
        assert body["effective"] is None
        assert [a["source"] for a in body["analyses"]] == ["suno"]

    async def test_a_foreign_version_is_not_owned(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        song = await world.song()
        stranger = await world.world.user(product_id=PRODUCT)

        async with world.factory() as session:
            owned, row = await read_audio_analysis(
                session, song.audio_id, stranger.id, stranger.product_id
            )

        assert (owned, row) == (False, None)


class TestListing:
    async def test_the_listing_reports_the_choice_and_what_consumers_read(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        world = analysis_world
        song = await world.song()
        await _store(world, song, SUNO, bpm=90.0)
        await _store(world, song, APEX, bpm=120.0)
        headers = bearer(song.user.id, product=PRODUCT)
        url = f"/v1/studio/audio/{song.audio_id}/analyses"

        automatic = (await client.get(url, headers=headers)).json()
        await _patch(client, song.user, song.audio_id, {"analysis_source": "apex"})
        chosen = (await client.get(url, headers=headers)).json()

        assert automatic["selected_source"] is None
        assert automatic["effective"]["source"] == "suno"
        assert chosen["selected_source"] == "apex"
        assert chosen["effective"]["source"] == "apex"
        assert chosen["effective"]["analyzer"] == "test/v1+key/test"
        assert {a["source"] for a in chosen["analyses"]} == {"suno", "apex"}

    async def test_the_choice_is_stored_on_the_audio_version_row(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        world = analysis_world
        song = await world.song()
        await _store(world, song, APEX, bpm=120.0)
        await _patch(client, song.user, song.audio_id, {"analysis_source": "apex"})

        async with world.factory() as session:
            stored = (
                await session.execute(
                    text("SELECT analysis_source FROM studio_track_audio WHERE id = :id"),
                    {"id": song.audio_id},
                )
            ).scalar_one()

        assert stored == "apex"
