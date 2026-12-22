"""Studio audio analysis - "Analyze beats" on any track audio version (S4-BTa).

Endpoints:
  POST /v1/studio/audio/{id}/analysis/jobs     - queue an analysis: 202, or 200 with the active one
  GET  /v1/studio/audio-analysis-jobs/{id}     - one job
  GET  /v1/studio/audio/{id}/analyses          - every analysis of the audio's file, and the choice

The job routes answer 404 until ``AUDIO_ANALYSIS_ENABLED`` (before authentication); the analyses
read needs only the studio, like ``GET …/analysis``. A request is explicit and free, and only
queues: an analyzer process runs the job. The choice between analyses is made with
``PATCH /v1/studio/audio/{id}`` (``analysis_source``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from litestar import Controller, Response, get, post
from litestar.di import Provide
from litestar.openapi.datastructures import ResponseSpec
from litestar.status_codes import HTTP_200_OK, HTTP_202_ACCEPTED
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies.auth import get_current_user_id
from src.api.schemas.errors import ErrorEnvelope
from src.api.schemas.studio_audio_analysis import AudioAnalysesOut, AudioAnalysisJobOut
from src.api.security import auth_guard
from src.api.security.studio import audio_analysis_guard, studio_feature_guard
from src.api.services.audio_analysis.request import AudioAnalysisRequestService

if TYPE_CHECKING:
    from collections.abc import Sequence

_NO_STORE = {"Cache-Control": "no-store"}


def _error(description: str) -> ResponseSpec:
    return ResponseSpec(data_container=ErrorEnvelope, description=description)


class StudioAudioAnalysisJobController(Controller):
    """Analysis jobs: request one, read one. 404 unless ``AUDIO_ANALYSIS_ENABLED``."""

    path = "/v1/studio"
    tags: Sequence[str] | None = ("Studio",)
    guards = [studio_feature_guard, audio_analysis_guard, auth_guard]  # noqa: RUF012
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @post(
        "/audio/{audio_id:uuid}/analysis/jobs",
        status_code=HTTP_202_ACCEPTED,
        responses={
            200: ResponseSpec(
                data_container=AudioAnalysisJobOut,
                description="The audio's file already has an active job: that one.",
            ),
            404: _error("audio_version_not_found."),
            422: _error("audio_too_long_for_analysis (detail.max_seconds)."),
            429: _error(
                "audio_analysis_rate_limited (detail.reason is active or hourly, detail.limit)."
            ),
        },
    )
    async def request_analysis(
        self,
        current_user_id: UUID,
        product_id: str,
        audio_id: UUID,
        session: AsyncSession,
        audio_analysis_request_service: AudioAnalysisRequestService,
    ) -> Response[AudioAnalysisJobOut]:
        """Queue an analysis of the audio version's file (free). Any origin, Suno songs included.

        ``202`` means queued: follow it through ``studio.audio_analysis.updated`` events or
        ``GET /audio-analysis-jobs/{id}``. A repeat while a job of the same file is active
        answers ``200`` with that job. Asking again once an ``apex`` analysis exists is allowed:
        it replaces the old one when the job succeeds.
        """
        request = await audio_analysis_request_service.request(
            audio_id, current_user_id, product_id
        )
        # Durable first: an event tells the client to fetch a row that must already exist.
        await session.commit()
        await audio_analysis_request_service.publish(request)
        return Response(
            content=request.out,
            status_code=HTTP_202_ACCEPTED if request.created else HTTP_200_OK,
            headers=_NO_STORE,
        )

    @get(
        "/audio-analysis-jobs/{job_id:uuid}",
        responses={404: _error("audio_analysis_job_not_found.")},
    )
    async def get_job(
        self,
        current_user_id: UUID,
        product_id: str,
        job_id: UUID,
        audio_analysis_request_service: AudioAnalysisRequestService,
    ) -> Response[AudioAnalysisJobOut]:
        """One job of the caller's."""
        out = await audio_analysis_request_service.get_job(job_id, current_user_id, product_id)
        return Response(content=out, headers=_NO_STORE)


class StudioAudioAnalysesController(Controller):
    """Every analysis of an audio version's file. Needs only the studio."""

    path = "/v1/studio"
    tags: Sequence[str] | None = ("Studio",)
    guards = [studio_feature_guard, auth_guard]  # noqa: RUF012
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @get(
        "/audio/{audio_id:uuid}/analyses",
        responses={404: _error("audio_version_not_found.")},
    )
    async def list_analyses(
        self,
        current_user_id: UUID,
        product_id: str,
        audio_id: UUID,
        audio_analysis_request_service: AudioAnalysisRequestService,
    ) -> Response[AudioAnalysesOut]:
        """The analyses of the audio's file (Suno's and Synthara's), the one in effect, the user's
        choice and the latest job."""
        out = await audio_analysis_request_service.list_analyses(
            audio_id, current_user_id, product_id
        )
        return Response(content=out, headers=_NO_STORE)
