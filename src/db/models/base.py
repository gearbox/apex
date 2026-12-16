"""SQLAlchemy declarative base shared by the persisted model classes."""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Base class for all database models."""
