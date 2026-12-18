"""SQLAlchemy declarative base shared by the persisted model classes."""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Base class for all database models."""

    # Fetch server-generated values (``server_default`` / SQL-expression ``onupdate``)
    # with RETURNING at flush, so reading e.g. ``updated_at`` after an UPDATE never
    # lazy-loads — a lazy load raises ``MissingGreenlet`` under AsyncSession. A model
    # with additional mapper args must include these via ``**Base.__mapper_args__``.
    # Cost: a flush that dirties many such rows issues one UPDATE … RETURNING per row
    # (no executemany batching) — use a Core ``update()`` for bulk writes.
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012
