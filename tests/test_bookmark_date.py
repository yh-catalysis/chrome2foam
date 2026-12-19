"""Check that the day a bookmark was added reaches the DB and the front matter."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path

import pytest

from chrome2foam.database import get_session, init_db
from chrome2foam.extractor import chrome_time
from chrome2foam.fetcher import build_frontmatter
from chrome2foam.models import Article

# 2025-03-31T20:00:00Z in Chrome time: microseconds since 1601-01-01 UTC.
CHROME_2025_03_31_20Z = str((1743451200 + 11644473600) * 1_000_000)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (CHROME_2025_03_31_20Z, datetime(2025, 3, 31, 20, 0, 0)),
        ("0", None),
        ("", None),
        (None, None),
        ("not a number", None),
        ("-1", None),
        ("9" * 30, None),
    ],
)
def test_chrome_time(value: object, expected: datetime | None) -> None:
    assert chrome_time(value) == expected


@pytest.fixture
def tokyo_time(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is not available on this platform")
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.usefixtures("tokyo_time")
def test_frontmatter_has_local_bookmark_date() -> None:
    article = Article(
        url="https://example.com/a",
        title="A",
        folder_path="Bar",
        bookmarked_at=datetime(2025, 3, 31, 20, 0, 0),
    )
    frontmatter = build_frontmatter(article)
    assert list(frontmatter) == ["title", "source", "date", "bookmarked", "category"]
    assert frontmatter["bookmarked"] == date(2025, 4, 1)  # 05:00 in Tokyo


def test_frontmatter_without_bookmark_date() -> None:
    article = Article(url="https://example.com/a", title="A", folder_path="Bar")
    assert "bookmarked" not in build_frontmatter(article)


def test_init_db_adds_column_to_existing_db(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        # The schema before bookmarked_at was added.
        conn.execute(
            "CREATE TABLE articles (url VARCHAR NOT NULL PRIMARY KEY, title VARCHAR,"
            " folder_path VARCHAR, status VARCHAR, added_at DATETIME)"
        )
        conn.execute(
            "INSERT INTO articles VALUES ('https://example.com/a', 'A', 'Bar', 'FETCHED',"
            " '2026-01-01 00:00:00')"
        )
    conn.close()

    engine = init_db(db)
    init_db(db)  # a second run must not try to add the column again
    with get_session(engine) as session:
        article = session.get(Article, "https://example.com/a")
        assert article is not None
        assert article.status == "FETCHED"
        assert article.bookmarked_at is None
    engine.dispose()
