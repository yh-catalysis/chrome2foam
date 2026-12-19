"""Database schema definitions."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Article(Base):
    __tablename__ = "articles"

    url: Mapped[str] = mapped_column(String, primary_key=True)
    title: Mapped[str] = mapped_column(String, default="")
    folder_path: Mapped[str] = mapped_column(String, default="")
    status: Mapped[str] = mapped_column(String, default="PENDING")
    # When the row was first inserted into the DB.
    added_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    # When the bookmark was added in Chrome (naive UTC); None when Chrome has no time.
    bookmarked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    # When sync found the bookmark gone from Chrome (naive UTC); only FETCHED rows are kept then.
    removed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)

    def __repr__(self) -> str:
        return f"<Article url={self.url!r} status={self.status!r}>"
