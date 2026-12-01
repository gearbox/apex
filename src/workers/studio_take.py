"""Periodic worker that sends queued studio shot takes to the video provider (S4b-5).

Leader-elected like the others (``studio_take_submitter``): one process ticks, and the standalone
``python -m src.workers.studio_take`` shares the lease with the in-process twin, so running both is
safe. The work of a tick is :class:`~src.api.services.studio_takes.submitter.StudioTakeSubmitter`'s;
a tick waits for the takes it claimed (each bounded by the provider's timeout). On shutdown a tick
still running after the drain budget is cancelled: its takes come back when their leases run out and
are claimed again.

A render request only queues; nothing else sends a take. ``STUDIO_TAKE_WORKER_IN_PROCESS=false`` is
therefore for a deployment that runs this standalone process.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
import traceback
from typing import TYPE_CHECKING, Final, NoReturn

import structlog

from src.workers.base import PeriodicWorker

if TYPE_CHECKING:
    from collections.abc import Callable

    from redis.asyncio import Redis

    from src.api.services.studio_takes.submitter import StudioTakeSubmitter
    from src.core.config import Settings

__all__ = ["WORKER_NAME", "StudioTakeTickError", "StudioTakeWorker"]

logger = structlog.get_logger(__name__)

WORKER_NAME: Final = "studio_take_submitter"
"""Feeds the leader-lease key; keep it stable across releases."""


class StudioTakeTickError(RuntimeError):
    """A tick failed. Carries only the cause's *type*: a database error's message can quote the
    parameters of the statement (a take's row holds the prompt)."""


class StudioTakeWorker(PeriodicWorker):
    """Runs the submitter's tick."""

    def __init__(
        self,
        *,
        submitter: StudioTakeSubmitter,
        interval_seconds: float,
        drain_timeout_seconds: float = 30.0,
        redis_enabled: bool = False,
        redis_client_factory: Callable[[], Redis],
    ) -> None:
        super().__init__(
            name=WORKER_NAME,
            interval_seconds=interval_seconds,
            drain_timeout_seconds=drain_timeout_seconds,
            redis_enabled=redis_enabled,
            redis_client_factory=redis_client_factory,
        )
        self._submitter = submitter

    async def run_once(self) -> None:
        """One tick: fail the overdue, claim the due, send what was claimed.

        Raises:
            StudioTakeTickError: A claim failed.
        """
        try:
            await self._submitter.tick()
        except Exception as exc:  # the tick guard: re-raised below, minus the message
            logger.error(  # noqa: TRY400 - an exception message can quote user data
                "studio_take.tick_failed",
                exc_type=type(exc).__name__,
                frames="".join(traceback.format_tb(exc.__traceback__)),
            )
            raise StudioTakeTickError(type(exc).__name__) from None


# -- the standalone process ----------------------------------------------------------------------


async def _run(settings: Settings, shutdown: asyncio.Event) -> None:
    """The standalone process: its own database, Redis pools and a Wan-only generation stack.

    Imported here, not at module level: the API process imports this module for the worker class
    alone, and must not load the whole generation stack twice.
    """
    from src.api.services.billing import BillingService
    from src.api.services.event_bus import EventBus
    from src.api.services.generation.rate_limiter import ModelRateLimiter
    from src.api.services.generation.service import GenerationService
    from src.api.services.generation.wan_provider import WanGenerationProvider
    from src.api.services.media_ingest.factory import (
        build_media_ingest_service,
        build_provider_video_ingest_service,
    )
    from src.api.services.model_studio.wan_job_service import WanJobService
    from src.api.services.ops_event_bus import OpsEventBus
    from src.api.services.pricing import PricingService
    from src.api.services.storage import R2StorageService, R2StorageSettings
    from src.api.services.studio_takes.events import StudioTakeEvents
    from src.api.services.studio_takes.submitter import StudioTakeSubmitter
    from src.api.services.video_jobs.cli import VideoWorkerDeps
    from src.api.services.video_jobs.receipts import build_accepted_task_receipts
    from src.core.enums import Provider
    from src.core.redis import get_operational_redis_client
    from src.db import init_db
    from src.workers.wan_video import WanVideoPollerCLI

    if not settings.studio_enabled or not settings.model_studio_configured:
        logger.error("studio_take_worker.not_enabled")
        sys.exit(1)
    if not settings.r2_configured:
        logger.error("studio_take_worker.r2_not_configured")
        sys.exit(1)
    db_manager = init_db(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        echo=settings.db_echo,
    )
    if settings.redis_url:
        from src.core.redis import init_operational_redis_pool, init_redis_pool

        init_redis_pool(
            settings.redis_url,
            socket_connect_timeout=settings.redis_socket_connect_timeout_seconds,
            socket_timeout=settings.redis_socket_timeout_seconds,
            health_check_interval=settings.redis_health_check_interval_seconds,
            max_connections=settings.redis_max_connections,
        )
        init_operational_redis_pool(
            settings.redis_url,
            socket_connect_timeout=settings.redis_operational_socket_connect_timeout_seconds,
            socket_timeout=settings.redis_operational_socket_timeout_seconds,
            health_check_interval=settings.redis_health_check_interval_seconds,
            max_connections=settings.redis_operational_max_connections,
        )

    storage = R2StorageService(
        R2StorageSettings(
            account_id=settings.r2_account_id,
            access_key_id=settings.r2_access_key_id,
            secret_access_key=settings.r2_secret_access_key,
            bucket_name=settings.r2_bucket_name,
            retention_days=settings.retention_days,
            max_upload_size_mb=settings.max_upload_size_mb,
            audio_upload_max_mb=settings.audio_upload_max_mb,
        )
    )
    billing = BillingService()
    event_bus = EventBus(enabled=settings.redis_url is not None)
    ops_event_bus = OpsEventBus(enabled=settings.redis_url is not None)
    receipt_db, receipts = build_accepted_task_receipts(settings, ops_event_bus)
    video_slots = asyncio.Semaphore(settings.media_ingest_video_concurrency)
    image_slots = asyncio.Semaphore(settings.media_ingest_image_concurrency)
    # The same Wan job service the poller process builds: the sending side needs only its client
    # and the receipts, but the service is one object.
    built = await WanVideoPollerCLI._build_job_service(
        VideoWorkerDeps(
            settings=settings,
            storage=storage,
            billing_service=billing,
            event_bus=event_bus,
            ops_event_bus=ops_event_bus,
            media_ingestor=build_media_ingest_service(
                settings, video_slots=video_slots, image_slots=image_slots
            ),
            provider_video_ingestor=build_provider_video_ingest_service(
                settings, video_slots=video_slots, image_slots=image_slots
            ),
            receipts=receipts,
        )
    )
    if not isinstance(built.service, WanJobService):  # pragma: no cover - the builder's type
        raise TypeError("the Wan builder returned another service")
    generation = GenerationService(
        providers={
            Provider.ALIBABA: WanGenerationProvider(
                wan_job_service=built.service,
                r2_storage=storage,
                input_url_ttl_seconds=settings.wan_input_url_ttl_seconds,
            )
        },
        billing_service=billing,
        pricing_service=PricingService(),
        rate_limiter=ModelRateLimiter(),
        event_bus=event_bus,
        ops_event_bus=ops_event_bus,
        retention_days=settings.retention_days,
    )
    worker = StudioTakeWorker(
        submitter=StudioTakeSubmitter(
            sessions=db_manager.session_factory,
            generation=generation,
            events=StudioTakeEvents(event_bus),
            settings=settings,
        ),
        interval_seconds=settings.studio_take_submit_interval_seconds,
        redis_enabled=settings.redis_url is not None,
        redis_client_factory=get_operational_redis_client,
    )
    await worker.start()
    logger.info("studio_take_worker.ready", hint="Press Ctrl+C to stop")

    await shutdown.wait()

    logger.info("studio_take_worker.shutting_down")
    await worker.stop()
    await built.close()
    await storage.close()
    await receipt_db.close()
    await db_manager.close()
    if settings.redis_url:
        from src.core.redis import close_redis_pool

        await close_redis_pool()
    logger.info("studio_take_worker.stopped")


def main() -> NoReturn:
    """Main entry point for the CLI."""
    parser = argparse.ArgumentParser(
        description="Studio shot take worker (sends queued takes to the video provider)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Needs the same environment as the API with STUDIO_ENABLED on and the Wan provider configured
(DATABASE_URL, REDIS_URL, R2_*, MODEL_STUDIO_*). Set STUDIO_TAKE_WORKER_IN_PROCESS=false in the API
only when this process runs.
        """,
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args()

    from src.core.config import get_settings
    from src.core.logging import configure_logging

    settings = get_settings()
    configure_logging(settings)
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    shutdown = asyncio.Event()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown.set)

    try:
        loop.run_until_complete(_run(settings, shutdown))
    except KeyboardInterrupt:
        pass
    finally:
        loop.close()

    sys.exit(0)


if __name__ == "__main__":
    main()
