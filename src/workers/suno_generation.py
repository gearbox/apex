"""Periodic worker that submits and polls Suno generations (S2b, SG-1).

Leader-elected like the video pollers (``suno_generation_poller``): one process ticks, and the
standalone ``python -m src.workers.suno_generation`` shares the lease with the in-process twin, so
running both is safe. The work of a tick is :class:`~src.api.services.suno_generation.processor.
SunoGenerationProcessor`'s; a tick waits for the rows it claimed (each bounded by Suno's
timeout). On shutdown, a tick still running after the drain budget is cancelled: its rows come
back when their leases run out, and a submit repeats under the same idempotency key.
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

from src.api.dependencies.suno import build_suno_stack
from src.api.services.event_bus import EventBus
from src.api.services.suno_generation.processor import SunoGenerationProcessor
from src.core.config import get_settings
from src.core.logging import configure_logging
from src.core.redis import get_operational_redis_client
from src.db import init_db
from src.studio.constraints import SUNO_SONGS_PER_GENERATION
from src.studio.services.suno_generation_events import SunoGenerationEvents
from src.workers.base import PeriodicWorker

if TYPE_CHECKING:
    from collections.abc import Callable

    from redis.asyncio import Redis

    from src.core.config import Settings

__all__ = ["WORKER_NAME", "SunoGenerationTickError", "SunoGenerationWorker"]

logger = structlog.get_logger(__name__)

WORKER_NAME: Final = "suno_generation_poller"
"""Feeds the leader-lease key; keep it stable across releases."""


class SunoGenerationTickError(RuntimeError):
    """A tick failed. Carries only the cause's *type*: a database error's message can quote the
    parameters of the statement (a generation's payload holds the user's lyrics)."""


class SunoGenerationWorker(PeriodicWorker):
    """Runs the processor's tick."""

    def __init__(
        self,
        *,
        processor: SunoGenerationProcessor,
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
        self._processor = processor

    async def run_once(self) -> None:
        """One tick: submit what is due, poll what is due.

        Raises:
            SunoGenerationTickError: A claim failed.
        """
        try:
            await self._processor.tick()
        except Exception as exc:  # the tick guard: re-raised below, minus the message
            logger.error(  # noqa: TRY400 - an exception message can quote user data
                "suno_generation.tick_failed",
                exc_type=type(exc).__name__,
                frames="".join(traceback.format_tb(exc.__traceback__)),
            )
            raise SunoGenerationTickError(type(exc).__name__) from None


async def _run(settings: Settings, shutdown: asyncio.Event) -> None:
    """The standalone process: its own database, Redis pools and Suno stack."""
    if not settings.suno_generation_active:
        logger.error("suno_generation_worker.not_enabled")
        sys.exit(1)
    db_manager = init_db(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        echo=settings.db_echo,
    )
    # The Suno link requires REDIS_URL (the settings check): events and the leader lease.
    if settings.redis_url is not None:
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
    stack = build_suno_stack(
        settings, db_manager.session_factory, max_clips=SUNO_SONGS_PER_GENERATION
    )
    worker = SunoGenerationWorker(
        processor=SunoGenerationProcessor(
            sessions=db_manager.session_factory,
            accounts=stack.accounts,
            suno=stack.client,
            creator=stack.creator,
            events=SunoGenerationEvents(EventBus(enabled=settings.redis_url is not None)),
            settings=settings,
        ),
        interval_seconds=settings.suno_generation_poll_interval_seconds,
        redis_enabled=settings.redis_url is not None,
        redis_client_factory=get_operational_redis_client,
    )
    await worker.start()
    logger.info("suno_generation_worker.ready", hint="Press Ctrl+C to stop")

    await shutdown.wait()

    logger.info("suno_generation_worker.shutting_down")
    await worker.stop()
    await stack.aclose()
    await db_manager.close()
    if settings.redis_url is not None:
        from src.core.redis import close_redis_pool

        await close_redis_pool()
    logger.info("suno_generation_worker.stopped")


def main() -> NoReturn:
    """Main entry point for the CLI."""
    parser = argparse.ArgumentParser(
        description="Suno generation worker (submits and polls generations)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Needs the same environment as the API with SUNO_GENERATION_ENABLED, SUNO_LINK_ENABLED and
STUDIO_ENABLED on (DATABASE_URL, REDIS_URL, SUNO_*, EXTERNAL_TOKEN_*). Set
SUNO_GENERATION_WORKER_IN_PROCESS=false in the API only when this process runs.
        """,
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args()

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
