"""Inspect the erasure of closed accounts, and hold one back.

    python -m src.cli.account_erasure pending
    python -m src.cli.account_erasure hold <user-id> --reason "police request 12/2027"
    python -m src.cli.account_erasure release <user-id>

A hold keeps the account's rows and stops its erasure. It does not stop the retention sweep, which
still deletes files that expire.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from uuid import UUID  # noqa: TC003 - Typer reads the annotations at runtime

import typer
from rich.console import Console
from sqlalchemy import select

from src.core.config import get_settings
from src.core.constants import SYSTEM_USER_ID
from src.core.uid import new_id
from src.db.models.admin import AdminAuditLog
from src.db.models.user import User
from src.db.repositories.account_erasure import AccountErasureRepository
from src.db.repositories.admin import AdminRepository
from src.db.session import DatabaseManager

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession

console = Console()
app = typer.Typer(name="account-erasure", help=__doc__, no_args_is_help=True)


async def pending(session: AsyncSession) -> list[tuple[UUID, str, str | None]]:
    """Closed accounts that still exist: id, date closed, hold reason."""
    rows = await session.execute(
        select(User.id, User.closed_at, User.erasure_hold_reason)
        .where(User.closed_at.is_not(None))
        .order_by(User.closed_at)
    )
    return [(user_id, f"{closed_at:%Y-%m-%d}", reason) for user_id, closed_at, reason in rows]


async def set_hold(session: AsyncSession, user_id: UUID, reason: str | None) -> bool:
    """Set or clear a hold and record it in the audit log. False when there is no such user."""
    user = await session.get(User, user_id)
    if user is None:
        return False
    await AccountErasureRepository(session).set_hold(user_id, reason)
    await AdminRepository(session).write_audit(
        AdminAuditLog(
            id=new_id(),
            actor_id=SYSTEM_USER_ID,
            target_user_id=user_id,
            product_id=user.product_id,
            action="erasure.hold" if reason else "erasure.release",
            detail=reason or "hold released",
            source="cli",
        )
    )
    return True


def _run[T](action: Callable[[AsyncSession], Awaitable[T]]) -> T:
    async def main() -> T:
        database = DatabaseManager(get_settings().database_url)
        try:
            async with database.session_factory.begin() as session:
                return await action(session)
        finally:
            await database.close()

    return asyncio.run(main())


@app.command("pending")
def pending_command() -> None:
    """List closed accounts that are not erased yet."""
    for user_id, closed_on, reason in _run(pending):
        console.print(f"{user_id}  closed {closed_on}" + (f"  HELD: {reason}" if reason else ""))


@app.command()
def hold(user_id: UUID, reason: str = typer.Option(..., "--reason", "-r")) -> None:
    """Keep an account until it is released."""
    _report(_run(lambda session: set_hold(session, user_id, reason)), "held")


@app.command()
def release(user_id: UUID) -> None:
    """Let the erasure of an account go ahead."""
    _report(_run(lambda session: set_hold(session, user_id, None)), "released")


def _report(found: bool, done: str) -> None:
    if not found:
        console.print("[red]No such user[/red]")
        raise typer.Exit(1)
    console.print(done)


if __name__ == "__main__":
    app()
