"""Fetch Suno analysis outside the request transaction and cache it by library asset."""

from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING

import msgspec

from src.api.schemas.studio_storyboards import AudioAnalysisOut
from src.core.audio_analysis import AudioAnalysis, AudioAnalysisSection, AudioBeat
from src.core.enums import AudioAnalysisSource, ExternalProvider, StudioTrackAudioOrigin
from src.core.library_ref import AssetRef
from src.db.repositories.library_audio_analysis import (
    LibraryAudioAnalysisRepository,
    analysis_content,
)
from src.db.repositories.studio_audio_analysis import read_audio_analysis
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.integrations.suno.errors import SunoUnavailable
from src.studio.errors import (
    AnalysisNotFound,
    AudioNotFromSuno,
    AudioVersionNotFound,
    SunoAnalysisMismatch,
    SunoAnalysisProcessing,
    SunoAnalysisUnavailable,
)

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.services.external_accounts.service import ExternalAccountService
    from src.db.models.library import LibraryAudioAnalysis
    from src.integrations.suno.port import SunoAnalysis, SunoClientPort

_MAX_PART_BYTES = 262144
_DURATION_TOLERANCE_MS = 1_000


def _to_ms(seconds: float) -> int | None:
    milliseconds = seconds * 1000
    return round(milliseconds) if math.isfinite(milliseconds) else None


def _contradicts_file(reported_s: float, duration_ms: int) -> bool:
    """Whether a duration Suno reported is not the stored file's."""
    reported = _to_ms(reported_s)
    return reported is None or abs(reported - duration_ms) > _DURATION_TOLERANCE_MS


def normalize_analysis(analysis: SunoAnalysis, duration_ms: int) -> AudioAnalysis:
    """Convert to milliseconds and discard unusable spans, without moving them."""
    beats: list[AudioBeat] = []
    previous = -1
    for beat in analysis.beats:
        time = _to_ms(beat.time_s)
        if time is not None and previous < time <= duration_ms:
            beats.append(AudioBeat(t_ms=time, bar=beat.bar_position))
            previous = time

    sections: list[AudioAnalysisSection] = []
    for section in analysis.sections:
        start, end = _to_ms(section.start_s), _to_ms(section.end_s)
        if start is not None and end is not None and 0 <= start < end <= duration_ms:
            sections.append(
                AudioAnalysisSection(
                    start_ms=start, end_ms=end, label=section.label.replace("\x00", "")[:40]
                )
            )

    bpm = analysis.bpm
    if bpm is not None:
        bpm = round(bpm, 2)
        if not 0 < bpm <= 9999.99:
            raise SunoUnavailable
    for part in (beats, sections):
        # Default separators include the spaces PostgreSQL adds to jsonb::text.
        if (
            len(json.dumps(msgspec.to_builtins(part), ensure_ascii=False).encode())
            > _MAX_PART_BYTES
        ):
            raise SunoUnavailable
    return AudioAnalysis(
        bpm=bpm,
        time_signature=analysis.time_signature,
        key=analysis.key.replace("\x00", "")[:40] if analysis.key is not None else None,
        beats=tuple(beats),
        sections=tuple(sections),
        dropped_beats=len(analysis.beats) - len(beats),
        dropped_sections=len(analysis.sections) - len(sections),
        partial=analysis.status == "processing",
    )


def _out(row: LibraryAudioAnalysis) -> AudioAnalysisOut:
    return AudioAnalysisOut(
        **msgspec.structs.asdict(analysis_content(row)),
        source=AudioAnalysisSource(row.source),
        created_at=row.created_at,
    )


async def get_audio_analysis(
    session: AsyncSession, audio_id: UUID, user_id: UUID, product_id: str
) -> AudioAnalysisOut:
    owned, analysis = await read_audio_analysis(session, audio_id, user_id, product_id)
    if not owned:
        raise AudioVersionNotFound
    if analysis is None:
        raise AnalysisNotFound
    return _out(analysis)


class SunoAnalysisImportService:
    def __init__(
        self, session: AsyncSession, *, accounts: ExternalAccountService, suno: SunoClientPort
    ) -> None:
        self._session = session
        self._accounts = accounts
        self._suno = suno
        self._audio = StudioTrackAudioRepository(session)
        self._analyses = LibraryAudioAnalysisRepository(session)

    async def import_for_audio(
        self, audio_id: UUID, user_id: UUID, product_id: str
    ) -> tuple[AudioAnalysisOut, bool]:
        """Fetch the analysis of the audio version's Suno song and cache it for its library asset.

        Suno computes the analysis in separate runs and serves each part as soon as its run
        completes. The beats arrive with the tempo, meter and key, and ``duration_s`` arrives
        with the **sections**. So there is no duration while the sections are still being
        computed (a partial import with beats only), nor in a completed analysis whose sections
        run failed. Both are stored. The duration is therefore compared with the file's only when
        Suno gave one. That check is defensive (the song id is the audio version's own), and
        :func:`normalize_analysis` drops every beat and section past the file's end either way.

        Returns:
            The stored analysis, and whether it is a new row.

        Raises:
            AudioVersionNotFound: The audio version is not the caller's, or was deleted meanwhile.
            AudioNotFromSuno: The audio version has no Suno song.
            SunoAnalysisProcessing: Neither beats nor sections are ready yet.
            SunoAnalysisUnavailable: Suno has no usable beats or sections for the song.
            SunoAnalysisMismatch: Suno's duration is more than 1 s from the file's.
        """
        audio = await self._audio.get(audio_id, user_id=user_id, product_id=product_id)
        if audio is None:
            raise AudioVersionNotFound
        song_id = audio.external_ref
        if audio.origin != StudioTrackAudioOrigin.SUNO.value or song_id is None:
            raise AudioNotFromSuno

        # The preceding transaction only read. No request connection is held across the call.
        await self._session.commit()
        analysis = await self._accounts.call_with_token(
            user_id,
            product_id,
            ExternalProvider.SUNO,
            lambda token: self._suno.get_analysis(token, song_id),
        )
        if analysis.status == "processing" and not (analysis.beats or analysis.sections):
            raise SunoAnalysisProcessing
        if analysis.status == "unavailable":
            raise SunoAnalysisUnavailable
        if analysis.duration_s is not None and _contradicts_file(
            analysis.duration_s, audio.duration_ms
        ):
            raise SunoAnalysisMismatch

        content = normalize_analysis(analysis, audio.duration_ms)
        if not content.beats and not content.sections:
            if analysis.status == "processing":
                raise SunoAnalysisProcessing
            raise SunoAnalysisUnavailable
        # The file and its source are immutable. Lock the audio to keep its hold alive while
        # saving, or return 404 if the caller deleted it during the fetch.
        if await self._audio.lock(audio_id, user_id=user_id, product_id=product_id) is None:
            raise AudioVersionNotFound
        row, created = await self._analyses.upsert(
            AssetRef(audio.source, audio.asset_id), AudioAnalysisSource.SUNO, content
        )
        return _out(row), created
