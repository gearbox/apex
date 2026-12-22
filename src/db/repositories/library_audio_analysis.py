"""Upsert and list the normalized analysis cache by typed asset and source."""

from __future__ import annotations

from typing import TYPE_CHECKING

import msgspec
from sqlalchemy import exists, func, select, update
from sqlalchemy.dialects.postgresql import insert

from src.core.audio_analysis import AudioAnalysis, AudioAnalysisSection, AudioBeat
from src.core.library_ref import LibraryAssetSource
from src.core.uid import new_id
from src.db.models.library import LibraryAudioAnalysis

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import InstrumentedAttribute

    from src.core.enums import AudioAnalysisSource
    from src.core.library_ref import AssetRef


def analysis_content(row: LibraryAudioAnalysis) -> AudioAnalysis:
    return AudioAnalysis(
        bpm=float(row.bpm) if row.bpm is not None else None,
        time_signature=row.time_signature,
        key=row.key,
        beats=msgspec.convert(row.beats, tuple[AudioBeat, ...]),
        sections=msgspec.convert(row.sections, tuple[AudioAnalysisSection, ...]),
        dropped_beats=row.dropped_beats,
        dropped_sections=row.dropped_sections,
        partial=row.partial,
    )


def _asset_column(asset: AssetRef) -> InstrumentedAttribute[UUID | None]:
    return (
        LibraryAudioAnalysis.upload_id
        if asset.source is LibraryAssetSource.UPLOAD
        else LibraryAudioAnalysis.output_id
    )


class LibraryAudioAnalysisRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert(
        self,
        asset: AssetRef,
        source: AudioAnalysisSource,
        analysis: AudioAnalysis,
        *,
        analyzer: str | None,
    ) -> tuple[LibraryAudioAnalysis, bool]:
        """Write through an owned asset's hold. An identical import leaves the row untouched.

        Identical means the same content **and** the same ``analyzer`` (``None`` for a ``suno``
        row, the analyzer's name for an ``apex`` one, as a CHECK enforces). Anything else replaces
        the row in place, so its id stays and ``created_at`` becomes when the current content was
        stored.
        """
        column = _asset_column(asset)
        values = {**msgspec.to_builtins(analysis), "analyzer": analyzer}
        inserted = await self._session.scalar(
            insert(LibraryAudioAnalysis)
            .values(**values, id=new_id(), source=source.value, **{column.key: asset.asset_id})
            .on_conflict_do_nothing(
                index_elements=[column, LibraryAudioAnalysis.source],
                index_where=column.is_not(None),
            )
            .returning(LibraryAudioAnalysis)
        )
        if inserted is not None:
            return inserted, True

        # Separate statement sees the winner of a concurrent insert in READ COMMITTED.
        result = await self._session.execute(
            select(LibraryAudioAnalysis)
            .where(column == asset.asset_id, LibraryAudioAnalysis.source == source.value)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        row = result.scalar_one()
        if analysis == analysis_content(row) and analyzer == row.analyzer:
            return row, False
        result = await self._session.execute(
            update(LibraryAudioAnalysis)
            .where(LibraryAudioAnalysis.id == row.id)
            .values(**values, created_at=func.now())
            .returning(LibraryAudioAnalysis)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one(), False

    async def exists(self, asset: AssetRef, source: AudioAnalysisSource) -> bool:
        """Whether the asset has an analysis from ``source``."""
        found = await self._session.scalar(
            select(
                exists().where(
                    _asset_column(asset) == asset.asset_id,
                    LibraryAudioAnalysis.source == source.value,
                )
            )
        )
        return bool(found)

    async def list_for_asset(self, asset: AssetRef) -> Sequence[LibraryAudioAnalysis]:
        """Every cached analysis of the asset (at most one per source), newest first.

        The caller has already established that the asset is the user's (through the audio
        version's hold).
        """
        result = await self._session.execute(
            select(LibraryAudioAnalysis)
            .where(_asset_column(asset) == asset.asset_id)
            .order_by(LibraryAudioAnalysis.created_at.desc(), LibraryAudioAnalysis.source)
            .execution_options(populate_existing=True)
        )
        return result.scalars().all()
