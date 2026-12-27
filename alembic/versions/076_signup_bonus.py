"""Sign-up bonus settings and the bonuses users earned.

Revision ID: 076
Revises: 075

* ``signup_bonus_settings``: one row per product, edited in the admin panel. Synthara starts at
  300 tokens and 100 bonuses per day; a product without a row gives no bonus.
* ``signup_bonuses``: at most one row per user, and per inbox and product.
* Every admin with a linked Telegram account is subscribed to ``signup_bonus.held``, as in 029, 032
  and 034: nothing else tells them that users are waiting.

Users who verified their email before this revision get nothing. The values are literals on
purpose: this migration does not move when the application does.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "076"
down_revision: str | Sequence[str] | None = "075"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NOTIFICATION_CLASS = "signup_bonus.held"


def upgrade() -> None:
    settings = op.create_table(
        "signup_bonus_settings",
        sa.Column("product_id", sa.String(length=32), nullable=False),
        sa.Column("tokens", sa.Integer(), nullable=False),
        sa.Column("daily_limit", sa.Integer(), nullable=False),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint("tokens >= 0", name="ck_signup_bonus_settings_tokens"),
        sa.CheckConstraint("daily_limit >= 1", name="ck_signup_bonus_settings_daily_limit"),
        sa.ForeignKeyConstraint(
            ["updated_by"],
            ["users.id"],
            name="fk_signup_bonus_settings_updated_by_users",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("product_id"),
    )
    op.bulk_insert(settings, [{"product_id": "synthara", "tokens": 300, "daily_limit": 100}])

    op.create_table(
        "signup_bonuses",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("product_id", sa.String(length=32), nullable=False),
        sa.Column("inbox_key", sa.String(length=64), nullable=False),
        sa.Column("tokens", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("tokens > 0", name="ck_signup_bonuses_tokens"),
        sa.CheckConstraint("status IN ('granted', 'held')", name="ck_signup_bonuses_status"),
        sa.CheckConstraint(
            "(status = 'granted') = (granted_at IS NOT NULL)",
            name="ck_signup_bonuses_granted_at",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_signup_bonuses_user_id_users", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_signup_bonuses_user_id"),
        sa.UniqueConstraint("product_id", "inbox_key", name="uq_signup_bonuses_product_inbox"),
    )
    op.create_index(
        "ix_signup_bonuses_product_status_created",
        "signup_bonuses",
        ["product_id", "status", "created_at"],
    )

    op.execute(
        sa.text("""
            INSERT INTO admin_notification_preferences
                (id, user_id, product_id, notification_class, min_interval_seconds)
            SELECT gen_random_uuid(), atl.user_id, atl.product_id, :notification_class, 0
            FROM admin_telegram_links atl
            ON CONFLICT (user_id, product_id, notification_class) DO NOTHING
        """).bindparams(notification_class=_NOTIFICATION_CLASS)
    )


def downgrade() -> None:
    # ``token_transactions`` keeps its rows of type ``signup_bonus``: balances don't change.
    op.execute(
        sa.text(
            "DELETE FROM admin_notification_preferences WHERE notification_class = :notification_class"
        ).bindparams(notification_class=_NOTIFICATION_CLASS)
    )
    op.drop_table("signup_bonuses")
    op.drop_table("signup_bonus_settings")
