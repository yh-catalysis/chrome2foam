"""Check that fetch spaces out requests per domain and runs other domains in parallel."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chrome2foam.cli import app
from chrome2foam.database import get_session, init_db
from chrome2foam.models import Article
from chrome2foam.scheduler import DomainScheduler, domain_of

DELAY = 0.2  # seconds the fake endpoint takes per request


class _SlowWorker(BaseHTTPRequestHandler):
    """Endpoint stand-in that records when each article's request starts and ends."""

    lock = threading.Lock()
    # (url, start, end)
    calls: list[tuple[str, float, float]] = []

    def do_POST(self) -> None:
        start = time.monotonic()
        length = int(self.headers["Content-Length"])
        url = json.loads(self.rfile.read(length))["url"]
        time.sleep(DELAY)
        body = json.dumps({"markdown": "# Hello"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        with self.lock:
            self.calls.append((url, start, time.monotonic()))

    def log_message(self, format: str, *args: object) -> None:
        """Keep the test output clean."""


@pytest.fixture
def worker_url() -> Iterator[str]:
    _SlowWorker.calls.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowWorker)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/api/fetch"
    server.shutdown()
    server.server_close()
    thread.join()


def _pending_db(tmp_path: Path, urls: list[str]) -> Path:
    db = tmp_path / "chrome2foam.db"
    engine = init_db(db)
    with get_session(engine) as session:
        for i, url in enumerate(urls):
            session.add(Article(url=url, title=f"Article {i}", folder_path="Bar"))
        session.commit()
    engine.dispose()
    return db


def _fetch(db: Path, tmp_path: Path, worker_url: str, *args: str) -> float:
    start = time.monotonic()
    result = CliRunner().invoke(
        app,
        ["fetch", "--db", str(db), "--endpoint", worker_url, "-o", str(tmp_path / "in"), *args],
    )
    assert result.exit_code == 0, result.output
    return time.monotonic() - start


def test_spacing_and_parallelism(tmp_path: Path, worker_url: str) -> None:
    urls = [f"https://a.example/{i}" for i in range(3)] + [f"https://{d}.example/0" for d in "bcde"]
    db = _pending_db(tmp_path, urls)
    interval = 0.3
    elapsed = _fetch(db, tmp_path, worker_url, "--concurrency", "3", "--interval", str(interval))

    calls = sorted(_SlowWorker.calls, key=lambda c: c[1])
    assert sorted(c[0] for c in calls) == sorted(urls)

    # Requests to one domain never overlap, and wait the interval after the response.
    a_calls = [c for c in calls if domain_of(c[0]) == "a.example"]
    assert len(a_calls) == 3
    for prev, nxt in zip(a_calls, a_calls[1:], strict=False):
        assert nxt[1] - prev[2] >= interval - 0.05

    # Never more requests at once than --concurrency.
    for _, start, _ in calls:
        assert sum(1 for _, s, e in calls if s <= start < e) <= 3

    # One by one it would take 7 * DELAY plus 2 intervals for a.example.
    assert elapsed < 7 * DELAY + 2 * interval

    engine = init_db(db)
    with get_session(engine) as session:
        assert {a.status for a in session.query(Article)} == {"FETCHED"}
    engine.dispose()


def test_resumes_with_remaining_pending(tmp_path: Path, worker_url: str) -> None:
    urls = [f"https://{d}.example/0" for d in "ab"]
    db = _pending_db(tmp_path, urls)
    engine = init_db(db)
    with get_session(engine) as session:
        article = session.get(Article, urls[0])
        assert article is not None
        article.status = "FETCHED"  # as if an earlier run got this far
        session.commit()
    engine.dispose()

    _fetch(db, tmp_path, worker_url)
    assert [c[0] for c in _SlowWorker.calls] == [urls[1]]


def test_scheduler_picks_the_domain_with_most_left() -> None:
    items = [("a", 1), ("b", 2), ("b", 3), ("c", 4)]
    scheduler: DomainScheduler[int] = DomainScheduler(items, interval=10)
    assert scheduler.pop(0) == ("b", 2)
    # b is busy, so a (seen before c) goes next; then c.
    assert scheduler.pop(0) == ("a", 1)
    assert scheduler.pop(0) == ("c", 4)
    assert scheduler.pop(0) is None
    assert scheduler.wait_time(0) is None  # b is busy: wait for it to finish

    scheduler.done("b", 5)
    assert scheduler.pop(14) is None
    assert scheduler.wait_time(14) == 1
    assert scheduler.pop(15) == ("b", 3)
    assert not scheduler


@pytest.mark.parametrize(
    ("url", "domain"),
    [("https://Example.COM/a", "example.com"), ("http://x.example:8080/", "x.example")],
)
def test_domain_of(url: str, domain: str) -> None:
    assert domain_of(url) == domain
