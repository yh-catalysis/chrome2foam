"""Check that fetched rows outlive their bookmarks and that dead links are not fetched again."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from chrome2foam import cli
from chrome2foam.cli import app
from chrome2foam.database import get_session, init_db
from chrome2foam.fetcher import FetchError, FetchResult, fetch_markdown, local_date
from chrome2foam.models import Article

KEPT = "https://example.com/kept"
FETCHED = "https://example.com/fetched"
PENDING = "https://example.com/pending"
DEAD = "https://example.com/dead"


def _write_bookmarks(urls: list[str]) -> None:
    children = [{"type": "url", "name": url.rsplit("/", 1)[1], "url": url} for url in urls]
    bookmarks = {"roots": {"bookmark_bar": {"type": "folder", "name": "Bar", "children": children}}}
    Path("Bookmarks").write_text(json.dumps(bookmarks), encoding="utf-8")


def _run(*args: str) -> str:
    result = CliRunner().invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.stdout


def _sync(urls: list[str]) -> str:
    _write_bookmarks(urls)
    return _run("sync", "--bookmarks", "Bookmarks")


def _set_status(url: str, status: str) -> None:
    with get_session(init_db("chrome2foam.db")) as session:
        session.get(Article, url).status = status
        session.commit()


def _row(url: str) -> Article | None:
    with get_session(init_db("chrome2foam.db")) as session:
        article = session.get(Article, url)
        if article is not None:
            session.expunge(article)
        return article


@pytest.fixture(autouse=True)
def _in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def test_sync_keeps_fetched_rows_removed_from_chrome() -> None:
    _sync([KEPT, FETCHED, PENDING])
    _set_status(FETCHED, "FETCHED")

    output = _sync([KEPT])
    assert "Processed 1 bookmarks (1 removed from DB, 1 fetched kept)." in output
    assert _row(PENDING) is None
    kept = _row(FETCHED)
    assert kept is not None
    assert kept.status == "FETCHED"
    assert kept.removed_at is not None
    assert _row(KEPT).removed_at is None

    # A later sync does not move the time it was found removed.
    first_removed_at = kept.removed_at
    assert "(0 removed from DB, 1 fetched kept)" in _sync([KEPT])
    assert _row(FETCHED).removed_at == first_removed_at


def test_sync_clears_removed_at_when_the_bookmark_returns() -> None:
    _sync([FETCHED])
    _set_status(FETCHED, "FETCHED")
    _sync([])
    assert _row(FETCHED).removed_at is not None

    _sync([FETCHED])
    returned = _row(FETCHED)
    assert returned.removed_at is None
    assert returned.status == "FETCHED"


def test_sync_deletes_gone_rows_removed_from_chrome() -> None:
    _sync([DEAD])
    _set_status(DEAD, "GONE")
    assert "(1 removed from DB, 0 fetched kept)" in _sync([])
    assert _row(DEAD) is None


def test_init_db_adds_removed_at_to_an_older_db() -> None:
    with sqlite3.connect("chrome2foam.db") as conn:
        conn.execute(
            "CREATE TABLE articles (url VARCHAR PRIMARY KEY, title VARCHAR,"
            " folder_path VARCHAR, status VARCHAR, added_at DATETIME)"
        )
    init_db("chrome2foam.db")
    with sqlite3.connect("chrome2foam.db") as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(articles)")}
    assert {"bookmarked_at", "removed_at"} <= columns


def _write_saved(path: str, text: str) -> None:
    file = Path("inbox", path)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")


def test_sync_recreates_rows_from_saved_files() -> None:
    _write_saved(
        "Bar/Tech/2026-01-01-fetched.md",
        f'---\ntitle: "Fetched"\nsource: "{FETCHED}"\ndate: 2026-01-01\n'
        'bookmarked: 2025-04-01\ncategory: "Bar/Tech"\n---\n\n# Fetched\n',
    )
    _write_saved("Bar/2026-01-01-kept.md", f'---\ntitle: "Kept"\nsource: "{KEPT}"\n---\n')
    _write_saved("Bar/note.md", '---\ntitle: "No source"\n---\n\n# Note\n')

    output = _sync([KEPT])
    assert "Recovered 1 articles from inbox." in output
    assert "Recreated 1 rows from files in inbox." in output

    recreated = _row(FETCHED)
    assert (recreated.status, recreated.title, recreated.folder_path) == (
        "FETCHED",
        "Fetched",
        "Bar/Tech",
    )
    assert local_date(recreated.bookmarked_at) == date(2025, 4, 1)
    assert recreated.removed_at is not None

    kept = _row(KEPT)
    assert (kept.status, kept.removed_at) == ("FETCHED", None)

    # The rows are there now, so the next sync has nothing to recreate.
    output = _sync([KEPT])
    assert "Recreated" not in output
    assert "(0 removed from DB, 1 fetched kept)" in output


@pytest.mark.parametrize(
    ("status_code", "body", "source_status", "gone"),
    [
        (502, {"error": {"message": f"Failed to fetch {DEAD}: HTTP 404 Not Found"}}, 404, True),
        (502, {"error": f"Failed to fetch {DEAD}: HTTP 410 Gone"}, 410, True),
        (502, {"error": {"message": f"Failed to fetch {DEAD}: HTTP 403 Forbidden"}}, 403, False),
        # The endpoint's own 404, e.g. a wrong endpoint URL, says nothing about the page.
        (404, {"error": {"message": "Not Found"}}, None, False),
        (500, {"error": {"message": "Internal server error"}}, None, False),
    ],
)
def test_fetch_error_reads_the_status_of_the_source(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    body: dict,
    source_status: int | None,
    gone: bool,
) -> None:
    def post(url: str, **_: object) -> httpx.Response:
        return httpx.Response(status_code, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    with pytest.raises(FetchError) as excinfo:
        fetch_markdown(DEAD, "https://worker.example/api/fetch")
    assert excinfo.value.status_code == status_code
    assert excinfo.value.source_status_code == source_status
    assert excinfo.value.gone is gone


def _fake_fetch(monkeypatch: pytest.MonkeyPatch, requested: list[str]) -> None:
    def fetch_one(url: str, endpoint: str, secret: str | None, **_: object) -> FetchResult:
        requested.append(url)
        if url == DEAD:
            raise FetchError("HTTP 502 Bad Gateway", 502, 404)
        return FetchResult("# Hello")

    monkeypatch.setattr(cli, "fetch_markdown", fetch_one)


def _fetch() -> str:
    return _run("fetch", "--endpoint", "https://worker.example/api/fetch", "--interval", "0")


def test_dead_link_becomes_gone_and_is_not_fetched_again(monkeypatch: pytest.MonkeyPatch) -> None:
    requested: list[str] = []
    _fake_fetch(monkeypatch, requested)
    _sync([DEAD, PENDING])
    _run("filter")

    assert "Fetched 1, errors 0, gone 1." in _fetch()
    assert _row(DEAD).status == "GONE"
    assert _run("errors", "--gone").strip() == f"Bar\t{DEAD}"
    assert "No ERROR articles." in _run("errors")
    assert _run("folders", "--status", "GONE").strip() == "Bar"

    _run("filter")
    assert _row(DEAD).status == "GONE"
    requested.clear()
    assert "Fetched 0, errors 0." in _fetch()
    assert requested == []


def test_filter_retry_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    _sync([DEAD])
    _set_status(DEAD, "GONE")

    output = _run("filter", "--retry-gone", "--dry-run")
    assert "GONE:         1 -> ERROR" in output
    assert "ERROR:        1 -> PENDING: 1, IGNORED: 0" in output
    assert _row(DEAD).status == "GONE"

    _run("filter", "--retry-gone")
    assert _row(DEAD).status == "PENDING"


def test_recreated_bookmarked_at_falls_on_the_same_local_day() -> None:
    assert local_date(cli._bookmarked_at(date(2025, 4, 1))) == date(2025, 4, 1)
    assert local_date(cli._bookmarked_at("2025-04-01")) == date(2025, 4, 1)
    assert local_date(cli._bookmarked_at(datetime(2025, 4, 1, 23, 0))) == date(2025, 4, 1)
    assert cli._bookmarked_at("not a date") is None
    assert cli._bookmarked_at(None) is None
