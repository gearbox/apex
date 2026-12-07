"""Studio plan schema v3: stored Suno options and longer style/delivery items.

Revision ID: 067
Revises: 066

Plan versions are rewritten with a final ``suno: null`` field and rehashed so their canonical
content and idempotency hashes match the application. Artist style arrays are widened to 1000.
The frozen document copies keep this migration independent of future application changes.
"""

import hashlib
from collections.abc import Iterator, Sequence
from typing import Any

import msgspec
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "067"
down_revision: str | Sequence[str] | None = "066"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BATCH = 500
_PLAN_HEAD = b"plan\n\n"


class _StyleV(msgspec.Struct, kw_only=True, frozen=True, forbid_unknown_fields=True):
    tags: list[str] = []
    avoid: list[str] = []


class _SectionV(msgspec.Struct, kw_only=True, frozen=True, forbid_unknown_fields=True):
    id: str
    kind: str
    label: str | None = None
    duration_seconds: int | None = None
    style: _StyleV = _StyleV()
    delivery: list[str] = []
    instrumental: bool = False
    notes: str | None = None


class _ControlsV3(msgspec.Struct, kw_only=True, frozen=True, forbid_unknown_fields=True):
    weirdness: float | None = None
    style_influence: float | None = None
    variety: int | None = None


class _SunoV3(msgspec.Struct, kw_only=True, frozen=True, forbid_unknown_fields=True):
    model: str | None = None
    vocal_gender: str | None = None
    controls: _ControlsV3 = _ControlsV3()


class _PlanV2(msgspec.Struct, kw_only=True, frozen=True, forbid_unknown_fields=True):
    title: str
    idea: str | None = None
    tempo_bpm: int | None = None
    instrumental: bool = False
    global_style: _StyleV = _StyleV()
    references: list[str] = []
    sections: list[_SectionV] = []


class _PlanV3(msgspec.Struct, kw_only=True, frozen=True, forbid_unknown_fields=True):
    title: str
    idea: str | None = None
    tempo_bpm: int | None = None
    instrumental: bool = False
    global_style: _StyleV = _StyleV()
    references: list[str] = []
    sections: list[_SectionV] = []
    suno: _SunoV3 | None = None


_VERSIONS = sa.table(
    "studio_document_versions",
    sa.column("id", postgresql.UUID(as_uuid=True)),
    sa.column("kind", sa.String),
    sa.column("schema_version", sa.SmallInteger),
    sa.column("content", postgresql.JSONB),
    sa.column("content_hash", sa.String),
)


def _version_batches(kind: str, schema_version: int) -> Iterator[list[Any]]:
    last: Any = None
    while True:
        query = (
            sa.select(_VERSIONS.c.id, _VERSIONS.c.content)
            .where(
                _VERSIONS.c.kind == kind,
                _VERSIONS.c.schema_version == schema_version,
            )
            .order_by(_VERSIONS.c.id)
            .limit(_BATCH)
        )
        if last is not None:
            query = query.where(_VERSIONS.c.id > last)
        batch = list(op.get_bind().execute(query))
        if not batch:
            return
        yield batch
        last = batch[-1][0]


def _rewrite(rows: list[tuple[Any, bytes]], schema_version: int) -> None:
    statement = (
        sa.update(_VERSIONS)
        .where(_VERSIONS.c.id == sa.bindparam("b_id"))
        .values(
            content=sa.bindparam("b_content", type_=postgresql.JSONB),
            content_hash=sa.bindparam("b_hash"),
            schema_version=schema_version,
        )
    )
    op.get_bind().execute(
        statement,
        [
            {
                "b_id": row_id,
                "b_content": msgspec.json.decode(encoded),
                "b_hash": hashlib.sha256(_PLAN_HEAD + encoded).hexdigest(),
            }
            for row_id, encoded in rows
        ],
    )


def _has_legacy_overflow() -> bool:
    def any_long(values: object, maximum: int) -> bool:
        return isinstance(values, list) and any(
            isinstance(value, str) and len(value) > maximum for value in values
        )

    for kind, schema_version in (("plan", 3), ("lyrics", 1)):
        for batch in _version_batches(kind, schema_version):
            for _, content in batch:
                if kind == "plan":
                    style = content.get("global_style") or {}
                    if any_long(style.get("tags"), 60) or any_long(style.get("avoid"), 60):
                        return True
                    sections = content.get("sections") or []
                    for section in sections:
                        section_style = section.get("style") or {}
                        if any_long(section_style.get("tags"), 60) or any_long(
                            section_style.get("avoid"), 60
                        ):
                            return True
                        if any_long(section.get("delivery"), 40):
                            return True
                else:
                    for section in content.get("sections") or []:
                        for line in section.get("lines") or []:
                            if any_long(line.get("delivery"), 40):
                                return True

    return bool(
        op.get_bind()
        .execute(
            sa.text(
                "SELECT EXISTS ("
                "SELECT 1 FROM studio_artists a "
                "WHERE EXISTS (SELECT 1 FROM unnest(a.style_tags) AS item(tag) "
                "WHERE length(tag) > 60) "
                "OR EXISTS (SELECT 1 FROM unnest(a.global_avoid) AS item(tag) "
                "WHERE length(tag) > 60))"
            )
        )
        .scalar_one()
    )


def upgrade() -> None:
    op.execute("LOCK TABLE studio_document_versions, studio_artists IN ACCESS EXCLUSIVE MODE")
    for batch in _version_batches("plan", 2):
        rewritten: list[tuple[Any, bytes]] = []
        for row_id, content in batch:
            plan = msgspec.convert(content, _PlanV2)
            plan_v3 = _PlanV3(
                title=plan.title,
                idea=plan.idea,
                tempo_bpm=plan.tempo_bpm,
                instrumental=plan.instrumental,
                global_style=plan.global_style,
                references=plan.references,
                sections=plan.sections,
                suno=None,
            )
            rewritten.append((row_id, msgspec.json.encode(plan_v3)))
        _rewrite(rewritten, 3)

    op.alter_column(
        "studio_artists",
        "style_tags",
        existing_type=postgresql.ARRAY(sa.String(length=60)),
        type_=postgresql.ARRAY(sa.String(length=1000)),
        existing_nullable=False,
    )
    op.alter_column(
        "studio_artists",
        "global_avoid",
        existing_type=postgresql.ARRAY(sa.String(length=60)),
        type_=postgresql.ARRAY(sa.String(length=1000)),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.execute("LOCK TABLE studio_document_versions, studio_artists IN ACCESS EXCLUSIVE MODE")

    non_null_suno = any(
        content.get("suno") is not None
        for batch in _version_batches("plan", 3)
        for _, content in batch
    )
    if non_null_suno:
        raise RuntimeError("cannot downgrade: one or more v3 plans contain Suno options")
    if _has_legacy_overflow():
        raise RuntimeError(
            "cannot downgrade: plan, lyrics or artist style/delivery items exceed the v2 limits"
        )

    for batch in _version_batches("plan", 3):
        rewritten: list[tuple[Any, bytes]] = []
        for row_id, content in batch:
            plan = msgspec.convert(content, _PlanV3)
            plan_v2 = _PlanV2(
                title=plan.title,
                idea=plan.idea,
                tempo_bpm=plan.tempo_bpm,
                instrumental=plan.instrumental,
                global_style=plan.global_style,
                references=plan.references,
                sections=plan.sections,
            )
            rewritten.append((row_id, msgspec.json.encode(plan_v2)))
        _rewrite(rewritten, 2)

    op.alter_column(
        "studio_artists",
        "style_tags",
        existing_type=postgresql.ARRAY(sa.String(length=1000)),
        type_=postgresql.ARRAY(sa.String(length=60)),
        existing_nullable=False,
    )
    op.alter_column(
        "studio_artists",
        "global_avoid",
        existing_type=postgresql.ARRAY(sa.String(length=1000)),
        type_=postgresql.ARRAY(sa.String(length=60)),
        existing_nullable=False,
    )
