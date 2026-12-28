"""Worker, storage and GPU halves of erasing a closed account; the SQL is an integration test."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from pydantic import ValidationError
from typer.testing import CliRunner

from src.api.services.account_erasure import ErasureResult
from src.api.services.gpu_session.closure import GpuSessionClosure
from src.api.services.storage.exceptions import StorageDeleteError
from src.api.services.storage.r2 import R2StorageService, R2StorageSettings
from src.cli import account_erasure as cli
from src.core.config import Settings
from src.workers.account_erasure import AccountErasureIncompleteError, AccountErasureWorker

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.unit

_USER_ID = UUID("00000000-0000-7000-8000-000000000001")


# -- worker ------------------------------------------------------------------------------------


def _worker(result: ErasureResult) -> AccountErasureWorker:
    return AccountErasureWorker(
        service=AsyncMock(run=AsyncMock(return_value=result)),
        interval=3600,
        redis_client_factory=MagicMock(),
    )


async def test_a_clean_run_is_a_healthy_tick() -> None:
    await _worker(ErasureResult(erased=3, failed=0)).run_once()


async def test_a_failed_erasure_fails_the_tick_so_health_reports_it() -> None:
    worker = _worker(ErasureResult(erased=1, failed=2))
    with pytest.raises(AccountErasureIncompleteError, match="2 account"):
        await worker.run_once()


@pytest.mark.parametrize("days", [0, 26])
def test_the_delay_leaves_time_before_the_promised_30_days(days: int) -> None:
    with pytest.raises(ValidationError, match="account_erasure_delay_days"):
        Settings(account_erasure_delay_days=days)


# -- files -------------------------------------------------------------------------------------


class _Bucket:
    """Just enough S3: pages of keys, and a delete that can refuse."""

    def __init__(
        self, pages: list[list[str]], *, refuse: str | None = None, down: Exception | None = None
    ) -> None:
        self.pages, self.refuse, self.down = pages, refuse, down
        self.prefix: str | None = None
        self.deleted: list[str] = []

    def get_paginator(self, _name: str) -> SimpleNamespace:
        return SimpleNamespace(paginate=self._paginate)

    async def _paginate(self, *, Bucket: str, Prefix: str) -> AsyncIterator[dict[str, Any]]:  # noqa: ARG002
        self.prefix = Prefix
        if self.down is not None:
            raise self.down
        for page in self.pages:
            yield {"Contents": [{"Key": key} for key in page]} if page else {}

    async def delete_objects(self, *, Bucket: str, Delete: dict[str, Any]) -> dict[str, Any]:  # noqa: ARG002
        keys = [item["Key"] for item in Delete["Objects"]]
        self.deleted += [key for key in keys if key != self.refuse]
        return {"Errors": [{"Key": self.refuse}]} if self.refuse in keys else {}


def _storage(monkeypatch: pytest.MonkeyPatch, bucket: _Bucket) -> R2StorageService:
    storage = R2StorageService(
        R2StorageSettings(
            account_id="a",
            access_key_id="k",
            secret_access_key="s",
            bucket_name="b",
            retention_days=7,
        )
    )

    @asynccontextmanager
    async def client() -> AsyncIterator[_Bucket]:
        yield bucket

    monkeypatch.setattr(storage, "_get_client", client)
    return storage


async def test_every_page_under_the_users_prefix_is_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid4()
    bucket = _Bucket([["a", "b"], [], ["c"]])

    assert await _storage(monkeypatch, bucket).delete_user_files(user_id) == 3
    assert bucket.deleted == ["a", "b", "c"]
    # The slash matters: a bare id would also match a longer one.
    assert bucket.prefix == f"users/{user_id}/"


@pytest.mark.parametrize(
    "bucket",
    [
        _Bucket([["a", "b"]], refuse="b"),
        _Bucket([], down=ClientError({"Error": {"Code": "503"}}, "ListObjectsV2")),
        _Bucket([], down=EndpointConnectionError(endpoint_url="https://r2.test")),
    ],
    ids=["one_refused", "r2_answers_503", "r2_unreachable"],
)
async def test_a_file_that_may_remain_is_an_error_not_an_empty_list(
    monkeypatch: pytest.MonkeyPatch, bucket: _Bucket
) -> None:
    storage = _storage(monkeypatch, bucket)
    with pytest.raises(StorageDeleteError):
        await storage.delete_user_files(_USER_ID)


# -- command line ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("arguments", "hold"),
    [
        (["hold", str(_USER_ID), "--reason", "case 12"], "case 12"),
        (["release", str(_USER_ID)], None),
    ],
)
@pytest.mark.parametrize("found", [True, False])
def test_the_commands_reach_the_database_with_what_was_typed(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str], hold: str | None, found: bool
) -> None:
    session, set_hold = object(), AsyncMock(return_value=found)

    @asynccontextmanager
    async def begin() -> AsyncIterator[object]:
        yield session

    database = MagicMock(close=AsyncMock())
    database.session_factory.begin = begin
    monkeypatch.setattr(cli, "DatabaseManager", MagicMock(return_value=database))
    monkeypatch.setattr(cli, "set_hold", set_hold)

    result = CliRunner().invoke(cli.app, arguments)

    assert result.exit_code == (0 if found else 1), result.output
    set_hold.assert_awaited_once_with(session, _USER_ID, hold)
    database.close.assert_awaited_once_with()


# -- GPU sessions at closure -------------------------------------------------------------------


async def test_closure_stops_every_live_session_even_when_one_refuses() -> None:
    first, second, user_id = uuid4(), uuid4(), uuid4()
    sessions = AsyncMock()
    sessions.list_user_sessions.return_value = [
        SimpleNamespace(id=first),
        SimpleNamespace(id=second),
    ]
    sessions.stop_session.side_effect = [RuntimeError("provider down"), MagicMock()]

    await GpuSessionClosure(sessions).stop_all(user_id, "vex")

    assert [call.kwargs["session_id"] for call in sessions.stop_session.await_args_list] == [
        first,
        second,
    ]
    assert all(call.kwargs["confirmed"] for call in sessions.stop_session.await_args_list)


async def test_closure_survives_a_gpu_stack_that_is_absent_or_failing() -> None:
    await GpuSessionClosure(None).stop_all(uuid4(), "synthara")
    await GpuSessionClosure(
        AsyncMock(list_user_sessions=AsyncMock(side_effect=RuntimeError("db down")))
    ).stop_all(uuid4(), "vex")
