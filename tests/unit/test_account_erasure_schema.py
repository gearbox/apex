"""The schema lets a user be erased: no foreign key can refuse the delete by surprise.

A new table that points at a user, or at anything a user's delete cascades to, either cascades,
is set to null, or is listed here on purpose.
"""

from __future__ import annotations

import importlib
import pkgutil

import pytest

import src.db.models as models
from src.db.models.base import Base

pytestmark = pytest.mark.unit

for _module in pkgutil.iter_modules(models.__path__):
    importlib.import_module(f"{models.__name__}.{_module.name}")

_CLEARED_FIRST = {  # by AccountErasureRepository.erase, in this order
    "generation_jobs.debit_transaction_id",
    "gpu_sessions.account_id",
    "token_transactions.account_id",
    "token_transactions.created_by",
}
_REFUSES_ON_PURPOSE = {
    "payments.account_id",  # accounting records
    "payments.created_by",
    "organizations.owner_id",  # other people's workspace
    "admin_audit_log.actor_id",  # staff
    "admin_permissions.granted_by",
    "payment_provider_state.updated_by",
    "pricing_catalog.created_by",
}
_KEPT_WITHOUT_THE_USER = {
    "admin_audit_log.target_user_id",
    "feedback_reports.user_id",
    "feedback_reports.resolved_by",
    "feedback_reports.job_id",
    "signup_bonus_settings.updated_by",
}


def _erased_tables() -> set[str]:
    erased = {"users"}
    while True:
        more = {
            table.name
            for table in Base.metadata.tables.values()
            for key in table.foreign_keys
            if key.column.table.name in erased and key.ondelete == "CASCADE"
        } - erased
        if not more:
            return erased
        erased |= more


def _references(erased: set[str]) -> dict[str, str]:
    """Foreign keys that could refuse the delete or outlive it: column -> ON DELETE.

    Between two erased tables, NO ACTION is fine: it is checked after the cascade, when both rows
    are gone. Not so for RESTRICT, which is checked at once, or for a second key to ``users``, which
    can name somebody else.
    """
    return {
        f"{table.name}.{key.parent.name}": key.ondelete or "NO ACTION"
        for table in Base.metadata.tables.values()
        for key in table.foreign_keys
        if (target := key.column.table.name) in erased | {"token_transactions"}
        and key.ondelete != "CASCADE"
        and (
            table.name not in erased
            or target in {"users", "token_transactions"}
            or key.ondelete == "RESTRICT"
        )
    }


def test_nothing_refuses_an_erasure_by_surprise() -> None:
    references = _references(_erased_tables())

    refusing = {column for column, action in references.items() if action != "SET NULL"}

    assert refusing == _CLEARED_FIRST | _REFUSES_ON_PURPOSE


def test_what_outlives_the_user_is_listed() -> None:
    references = _references(_erased_tables())

    assert {c for c, action in references.items() if action == "SET NULL"} == _KEPT_WITHOUT_THE_USER


def test_every_table_with_a_user_id_is_erased_or_unlinked() -> None:
    erased = _erased_tables()
    left = {
        table.name
        for table in Base.metadata.tables.values()
        if "user_id" in table.columns and table.name not in erased
    }

    assert left == {"feedback_reports"}
