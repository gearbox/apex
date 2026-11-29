"""Where an audio version or a timeline came from is the server's to say (prompt §7.2)."""

from __future__ import annotations

import inspect

import msgspec
import pytest

from src.api.schemas.studio import TimelineCreate, TrackAudioCreate
from src.core.enums import ExternalProvider, StudioTrackAudioOrigin
from src.studio.services.timeline import TimelineService
from src.studio.services.track_audio import AudioSource, TrackAudioService

pytestmark = pytest.mark.unit


def test_an_upload_names_nothing_external() -> None:
    source = AudioSource.upload()

    assert (source.origin, source.external_provider, source.external_ref) == (
        StudioTrackAudioOrigin.UPLOAD,
        None,
        None,
    )


def test_a_suno_source_names_the_song() -> None:
    source = AudioSource.suno("7c1d2e3f-8a9b-4c0d-9e1f-2a3b4c5d6e7f")

    assert (source.origin, source.external_provider, source.external_ref) == (
        StudioTrackAudioOrigin.SUNO,
        ExternalProvider.SUNO,
        "7c1d2e3f-8a9b-4c0d-9e1f-2a3b4c5d6e7f",
    )


@pytest.mark.parametrize("song_id", ["", "x" * 65])
def test_a_song_id_must_fit_its_column(song_id: str) -> None:
    with pytest.raises(ValueError, match="1 to 64"):
        AudioSource.suno(song_id)


@pytest.mark.parametrize(
    ("method", "keyword"),
    [(TrackAudioService.create, "source"), (TimelineService.create, "origin")],
    ids=["audio", "timeline"],
)
def test_the_keyword_is_required_so_nothing_writes_it_by_default(
    method: object, keyword: str
) -> None:
    parameter = inspect.signature(method).parameters[keyword]  # type: ignore[arg-type]

    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


@pytest.mark.parametrize(
    "extra",
    ['"origin":"suno"', '"source":"suno"', '"external":{"provider":"suno","ref":"s"}'],
)
def test_the_attach_request_cannot_name_an_origin(extra: str) -> None:
    body = f'{{"asset":"upload:00000000-0000-0000-0000-000000000001",{extra}}}'

    with pytest.raises(msgspec.ValidationError, match="unknown field"):
        msgspec.json.decode(body.encode(), type=TrackAudioCreate)


def test_the_timeline_request_cannot_name_an_origin() -> None:
    with pytest.raises(msgspec.ValidationError, match="unknown field"):
        msgspec.json.decode(b'{"content":{"sections":[]},"origin":"aligner"}', type=TimelineCreate)
