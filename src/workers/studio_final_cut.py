"""Periodic worker that assembles queued studio final cuts into music videos.

Leader-elected like the others (``studio_final_cut_assembler``): one process ticks, and the
standalone ``python -m src.workers.studio_final_cut`` shares the lease with the in-process twin, so
running both is safe. The work is
:class:`~src.api.services.studio_final_cuts.assembler.FinalCutAssembler`'s.

A tick claims at most one cut and assembles it **in its own task**: an encode takes minutes, and
awaiting it would leave the heartbeat stale and the leader lease unrenewed. While one cut is being
assembled, ticks do nothing. On shutdown the assembly gets the drain budget and is then cancelled:
its cut stays ``running`` until its lease runs out and is claimed again.

A request only queues; nothing else assembles. ``STUDIO_FINAL_CUT_WORKER_IN_PROCESS=false`` is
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

    from src.api.services.studio_final_cuts.assembler import FinalCutAssembler
    from src.core.config import Settings

__all__ = ["WORKER_NAME", "StudioFinalCutTickError", "StudioFinalCutWorker"]

logger = structlog.get_logger(__name__)

WORKER_NAME: Final = "studio_final_cut_assembler"
"""Feeds the leader-lease key; keep it stable across releases."""


class StudioFinalCutTickError(RuntimeError):
    """A tick failed. Carries only the cause's *type*: a database error's message can quote the
    parameters of the statement."""


class StudioFinalCutWorker(PeriodicWorker):
    """Claims one cut at a time and runs its assembly."""

    def __init__(
        self,
        *,
        assembler: FinalCutAssembler,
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
        self._assembler = assembler
        self._drain = drain_timeout_seconds
        self._job: asyncio.Task[None] | None = None

    @property
    def is_assembling(self) -> bool:
        """Whether this process is making a video right now."""
        return self._job is not None and not self._job.done()

    async def run_once(self) -> None:
        """One tick: when free, take back expired leases, claim the oldest cut and start it.

        Raises:
            StudioFinalCutTickError: The sweep or the claim failed.
        """
        if self.is_assembling:
            return
        try:
            cut = await self._assembler.claim()
        except Exception as exc:  # the tick guard: re-raised below, minus the message
            logger.error(  # noqa: TRY400 - an exception message can quote user data
                "studio.final_cut.tick_failed",
                exc_type=type(exc).__name__,
                frames="".join(traceback.format_tb(exc.__traceback__)),
            )
            raise StudioFinalCutTickError(type(exc).__name__) from None
        if cut is None:
            return
        self._job = asyncio.create_task(
            self._assembler.assemble(cut), name=f"studio-final-cut-{cut.id}"
        )
        self._job.add_done_callback(self._job_done)

    def _job_done(self, job: asyncio.Task[None]) -> None:
        if job.cancelled():
            return
        if (exc := job.exception()) is not None:  # recording the failure failed: the lease ends it
            logger.error(
                "studio.final_cut.job_failed", task=job.get_name(), exc_type=type(exc).__name__
            )

    async def stop(self) -> None:
        """Stop ticking, then give a running assembly the drain budget before cancelling it."""
        await super().stop()
        job = self._job
        if job is None or job.done():
            return
        _, still_running = await asyncio.wait({job}, timeout=self._drain)
        if still_running:
            logger.warning("studio.final_cut.drain_timeout")
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)


# -- the standalone process ----------------------------------------------------------------------


async def _run(settings: Settings, shutdown: asyncio.Event) -> None:
    """The standalone process: its own database, Redis pools, storage and assembler.

    Imported here, not at module level: the API process imports this module for the worker class
    alone.
    """
    from src.api.services.billing import BillingService
    from src.api.services.event_bus import EventBus
    from src.api.services.storage import R2StorageService, R2StorageSettings
    from src.api.services.studio_final_cuts.assembler import build_final_cut_assembler
    from src.core.redis import get_operational_redis_client
    from src.db import init_db

    if not settings.studio_enabled:
        logger.error("studio_final_cut_worker.not_enabled")
        sys.exit(1)
    if not settings.r2_configured:
        logger.error("studio_final_cut_worker.r2_not_configured")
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
    worker = StudioFinalCutWorker(
        assembler=build_final_cut_assembler(
            settings,
            sessions=db_manager.session_factory,
            storage=storage,
            billing=BillingService(),
            event_bus=EventBus(enabled=settings.redis_url is not None),
        ),
        interval_seconds=settings.studio_final_cut_interval_seconds,
        redis_enabled=settings.redis_url is not None,
        redis_client_factory=get_operational_redis_client,
    )
    await worker.start()
    logger.info("studio_final_cut_worker.ready", hint="Press Ctrl+C to stop")

    await shutdown.wait()

    logger.info("studio_final_cut_worker.shutting_down")
    await worker.stop()
    await storage.close()
    await db_manager.close()
    if settings.redis_url:
        from src.core.redis import close_redis_pool

        await close_redis_pool()
    logger.info("studio_final_cut_worker.stopped")


def main() -> NoReturn:
    """Main entry point for the CLI."""
    parser = argparse.ArgumentParser(
        description="Studio final cut worker (assembles picked takes and the song into a video)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Needs the same environment as the API with STUDIO_ENABLED on (DATABASE_URL, REDIS_URL, R2_*) and
ffmpeg / ffprobe on the path. Set STUDIO_FINAL_CUT_WORKER_IN_PROCESS=false in the API only when
this process runs.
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
