"""Shared safe logging for Suno transports."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from src.integrations.suno.errors import SunoError

__all__ = ["log_call"]

logger = structlog.get_logger(__name__)


def log_call(
    method: str,
    template: str,
    status: int | None,
    started: float,
    error: SunoError | None,
    *,
    suno_code: str | None = None,
    suno_reason: str | None = None,
    suno_request_id: str | None = None,
) -> None:
    """Log one Suno call using only a path template and validated machine fields."""
    log = logger.info if error is None else logger.warning
    machine_fields = (
        {}
        if error is None
        else {
            "suno_code": suno_code,
            "suno_reason": suno_reason,
            "suno_request_id": suno_request_id,
        }
    )
    log(
        "suno.call",
        method=method,
        path=template,
        status=status,
        duration_ms=round((time.monotonic() - started) * 1000),
        error=None if error is None else error.code,
        **machine_fields,
    )
