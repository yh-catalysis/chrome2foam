"""Database engine and session management."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

from chrome2foam.models import Base

_DEFAULT_DB = "chrome2foam.db"


def get_engine(db_path: str | Path = _DEFAULT_DB):
    """Create a SQLAlchemy engine for the given SQLite path."""
    url = f"sqlite:///{db_path}"
    return create_engine(url)


def init_db(db_path: str | Path = _DEFAULT_DB):
    """Create tables if they do not exist yet and return the engine.

    ``create_all`` does not add columns to an existing table, so columns added in
    later versions are added here.
    """
    engine = get_engine(db_path)
    Base.metadata.create_all(engine)
    _add_missing_columns(engine)
    return engine


# Columns added after the first release, as (table, column, SQL type).
_ADDED_COLUMNS = [
    ("articles", "bookmarked_at", "DATETIME"),
    ("articles", "removed_at", "DATETIME"),
]


def _add_missing_columns(engine) -> None:
    existing = {
        table: {col["name"] for col in inspect(engine).get_columns(table)}
        for table in {table for table, _, _ in _ADDED_COLUMNS}
    }
    with engine.begin() as conn:
        for table, column, sql_type in _ADDED_COLUMNS:
            if column not in existing[table]:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}"))


def get_session(engine) -> Session:
    """Return a new session bound to *engine*."""
    return Session(engine)
