"""When a user closed their account, and an operator's hold on erasing it.

Revision ID: 077
Revises: 076

* ``users.closed_at``: set by self-closure only. An account an admin deactivated has none, so it
  is never erased. Accounts closed before this revision have none either: nothing recorded who
  deactivated them, and a guess would delete data irreversibly.
* ``users.erasure_hold_reason``: set while an account must be preserved.
* The ledger's immutability trigger learns one exception. In a transaction that names a closed user
  in ``apex.erasing_user``, that user's own ledger rows can be deleted, and ``created_by`` can be
  cleared where it names them. Every other update or delete is refused as before.

Downgrading loses the columns and restores the trigger without the exception.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "077"
down_revision: str | Sequence[str] | None = "076"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FUNCTION = """
    CREATE OR REPLACE FUNCTION prevent_token_transaction_mutation()
    RETURNS trigger LANGUAGE plpgsql AS $$
    {body}
    $$
"""

_REFUSE_ALL = """BEGIN
        RAISE EXCEPTION 'token_transactions rows are immutable';
    END;"""

_ALLOW_ERASURE = """DECLARE
        erasing uuid := nullif(current_setting('apex.erasing_user', true), '')::uuid;
    BEGIN
        IF erasing IS NOT NULL
            AND EXISTS (SELECT 1 FROM users WHERE id = erasing AND closed_at IS NOT NULL)
        THEN
            IF TG_OP = 'DELETE' AND EXISTS (
                SELECT 1 FROM token_accounts WHERE id = OLD.account_id AND user_id = erasing
            ) THEN
                RETURN OLD;
            END IF;
            IF TG_OP = 'UPDATE' AND OLD.created_by = erasing AND NEW.created_by IS NULL
                AND to_jsonb(NEW) - 'created_by' = to_jsonb(OLD) - 'created_by'
            THEN
                RETURN NEW;
            END IF;
        END IF;
        RAISE EXCEPTION 'token_transactions rows are immutable';
    END;"""


def upgrade() -> None:
    op.add_column("users", sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("erasure_hold_reason", sa.Text(), nullable=True))
    # Reactivating a closed account without clearing closed_at would get a live account erased.
    op.create_check_constraint(
        "ck_users_closed_is_inactive", "users", "closed_at IS NULL OR NOT is_active"
    )
    op.create_index(
        "ix_users_closed_at", "users", ["closed_at"], postgresql_where="closed_at IS NOT NULL"
    )
    op.execute(_FUNCTION.format(body=_ALLOW_ERASURE))


def downgrade() -> None:
    op.execute(_FUNCTION.format(body=_REFUSE_ALL))
    op.drop_index("ix_users_closed_at", table_name="users")
    op.drop_constraint("ck_users_closed_is_inactive", "users", type_="check")
    op.drop_column("users", "erasure_hold_reason")
    op.drop_column("users", "closed_at")
