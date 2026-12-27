"""Run the CLI from sync to fetch, so that CI notices when a dependency update breaks it."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chrome2foam.cli import app

BOOKMARKS = {
    "roots": {
        "bookmark_bar": {
            "type": "folder",
            "name": "Bar",
            "children": [
                {
                    "type": "url",
                    "name": "Article",
                    "url": "https://example.com/article",
                    # 2025-04-01T12:00:00Z: the same day in every time zone from UTC-11 to UTC+11.
                    "date_added": str((1743508800 + 11644473600) * 1_000_000),
                },
                # The default filter rules ignore top-level pages.
                {"type": "url", "name": "Top", "url": "https://example.com/"},
            ],
        },
    },
}


class _FakeWorker(BaseHTTPRequestHandler):
    """Stand-in for the Cloudflare Workers endpoint."""

    received: list[tuple[str | None, dict]] = []
    # metadata to return, by article URL
    metadata: dict[str, dict] = {}

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        request = json.loads(self.rfile.read(length))
        self.received.append((self.headers["Authorization"], request))
        response: dict = {"markdown": "# Hello"}
        if request["url"] in self.metadata:
            response["metadata"] = self.metadata[request["url"]]
        body = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Keep the test output clean."""


@pytest.fixture
def worker_url() -> Iterator[str]:
    _FakeWorker.received.clear()
    _FakeWorker.metadata.clear()
    server = HTTPServer(("127.0.0.1", 0), _FakeWorker)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/api/fetch"
    server.shutdown()
    server.server_close()
    thread.join()


def _run(*args: str) -> str:
    result = CliRunner().invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def test_sync_filter_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_url: str
) -> None:
    # sync and filter write their config files to the current directory.
    monkeypatch.chdir(tmp_path)
    Path("Bookmarks").write_text(json.dumps(BOOKMARKS), encoding="utf-8")

    assert "Processed 2 bookmarks" in _run("sync", "--bookmarks", "Bookmarks")
    # The second run goes through the conflict path of the UPSERT.
    assert "Processed 2 bookmarks" in _run("sync", "--bookmarks", "Bookmarks")

    assert "IGNORED:      0 ->      1" in _run("filter")

    assert "Fetched 1, errors 0." in _run("fetch", "--endpoint", worker_url, "--secret", "token")
    assert _FakeWorker.received == [
        (
            "Bearer token",
            {
                "url": "https://example.com/article",
                "mainContent": True,
                "omitJsonLd": True,
                "multiPage": True,
            },
        )
    ]

    saved = list(Path("inbox/Bar").glob("*-Article.md"))
    assert len(saved) == 1
    text = saved[0].read_text(encoding="utf-8")
    assert "# Hello" in text
    assert "\nbookmarked: 2025-04-01\n" in text

    assert _run("folders", "--status", "FETCHED").strip() == "Bar"
    assert "No ERROR articles." in _run("errors")


def test_fetch_warns_about_untagged_articles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_url: str
) -> None:
    monkeypatch.chdir(tmp_path)
    urls = [f"https://example.com/{name}" for name in ("ok", "empty", "failed")]
    bookmarks = {
        "roots": {
            "bookmark_bar": {
                "type": "folder",
                "name": "Bar",
                "children": [{"type": "url", "name": url, "url": url} for url in urls],
            }
        }
    }
    Path("Bookmarks").write_text(json.dumps(bookmarks), encoding="utf-8")
    _FakeWorker.metadata.update(
        {
            urls[0]: {"tags": {"status": "ok"}},
            urls[1]: {"tags": {"status": "empty"}},
            urls[2]: {"tags": {"status": "failed", "error": "Daily limit reached"}},
        }
    )
    _run("sync", "--bookmarks", "Bookmarks")

    result = CliRunner().invoke(app, ["fetch", "--endpoint", worker_url, "--interval", "0"])
    assert result.exit_code == 0, result.output
    assert "Fetched 3, errors 0, without tags 2." in result.stdout
    assert result.stderr.splitlines() == [
        f"WARNING saved without tags {urls[1]}: empty",
        f"WARNING saved without tags {urls[2]}: failed: Daily limit reached",
    ]


def test_fetch_counts_whole_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_url: str
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("Bookmarks").write_text(json.dumps(BOOKMARKS), encoding="utf-8")
    _FakeWorker.metadata["https://example.com/article"] = {"mainContent": {"selector": None}}
    _run("sync", "--bookmarks", "Bookmarks")

    result = CliRunner().invoke(app, ["fetch", "--endpoint", worker_url, "--interval", "0"])
    assert result.exit_code == 0, result.output
    assert "Fetched 2, errors 0, whole page 1." in result.stdout
    assert result.stderr == "WHOLE PAGE saved https://example.com/article\n"
    assert "No ERROR articles." in _run("errors")


def test_fetch_no_main_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_url: str
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("Bookmarks").write_text(json.dumps(BOOKMARKS), encoding="utf-8")
    _run("sync", "--bookmarks", "Bookmarks")
    _run("filter")

    _run("fetch", "--endpoint", worker_url, "--no-main-content")
    assert [body for _, body in _FakeWorker.received] == [{"url": "https://example.com/article"}]


@pytest.mark.parametrize(
    ("args", "keys"),
    [
        ([], {"mainContent", "omitJsonLd", "multiPage"}),
        (["--no-multi-page"], {"mainContent", "omitJsonLd"}),
        (["--no-main-content"], set()),
        (["--no-main-content", "--multi-page"], {"multiPage"}),
    ],
)
def test_fetch_request_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    worker_url: str,
    args: list[str],
    keys: set[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("Bookmarks").write_text(json.dumps(BOOKMARKS), encoding="utf-8")
    _run("sync", "--bookmarks", "Bookmarks")
    _run("filter")

    _run("fetch", "--endpoint", worker_url, *args)
    [(_, body)] = _FakeWorker.received
    assert body == {"url": "https://example.com/article", **dict.fromkeys(keys, True)}


def test_fetch_lists_partial_articles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_url: str
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("Bookmarks").write_text(json.dumps(BOOKMARKS), encoding="utf-8")
    url = "https://example.com/article"
    _FakeWorker.metadata[url] = {
        "multiPage": {
            "pages": [url],
            "complete": False,
            "stopReason": "failed",
            "error": "HTTP 503",
        }
    }
    _run("sync", "--bookmarks", "Bookmarks")

    result = CliRunner().invoke(app, ["fetch", "--endpoint", worker_url, "--interval", "0"])
    assert result.exit_code == 0, result.output
    assert "Fetched 2, errors 0, partial 1." in result.stdout
    assert result.stderr == f"PARTIAL saved {url}: failed: HTTP 503 after 1 page(s)\n"
