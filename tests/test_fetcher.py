"""Check that fetch errors carry the reason the endpoint gave."""

from __future__ import annotations

import httpx
import pytest

from chrome2foam.fetcher import FetchError, fetch_markdown
from chrome2foam.models import Article

ENDPOINT = "https://worker.example/api/fetch"
ARTICLE = Article(url="https://example.com/article", title="Article", folder_path="Bar")


def _respond(monkeypatch: pytest.MonkeyPatch, response: httpx.Response) -> None:
    def post(url: str, **_: object) -> httpx.Response:
        response.request = httpx.Request("POST", url)
        return response

    monkeypatch.setattr(httpx, "post", post)


def _error_message(monkeypatch: pytest.MonkeyPatch, response: httpx.Response) -> str:
    _respond(monkeypatch, response)
    with pytest.raises(FetchError) as excinfo:
        fetch_markdown(ARTICLE.url, ENDPOINT)
    return str(excinfo.value)


def test_returns_markdown(monkeypatch: pytest.MonkeyPatch) -> None:
    _respond(monkeypatch, httpx.Response(200, json={"markdown": "# Hello"}))
    result = fetch_markdown(ARTICLE.url, ENDPOINT)
    assert result.markdown == "# Hello"
    assert result.tag_status is None


def test_returns_text_body(monkeypatch: pytest.MonkeyPatch) -> None:
    _respond(monkeypatch, httpx.Response(200, text="# Plain"))
    assert fetch_markdown(ARTICLE.url, ENDPOINT).markdown == "# Plain"


@pytest.mark.parametrize(
    ("metadata", "status", "error"),
    [
        ({"tags": {"status": "ok"}}, "ok", None),
        ({"tags": {"status": "empty"}}, "empty", None),
        ({"tags": {"status": "failed", "error": "Daily\n  limit"}}, "failed", "Daily limit"),
        ({"tags": {"error": "no status"}}, None, None),
        ({"tags": "failed"}, None, None),
        ({}, None, None),
        ("not a dict", None, None),
    ],
)
def test_tag_report(
    monkeypatch: pytest.MonkeyPatch, metadata: object, status: str | None, error: str | None
) -> None:
    body = {"markdown": "# Hello", "metadata": metadata}
    _respond(monkeypatch, httpx.Response(200, json=body))
    result = fetch_markdown(ARTICLE.url, ENDPOINT)
    assert (result.tag_status, result.tag_error) == (status, error)


@pytest.mark.parametrize(
    ("metadata", "whole_page"),
    [
        ({"mainContent": {"selector": None}}, True),
        ({"mainContent": {"selector": "article"}}, False),
        ({"mainContent": {}}, False),
        ({"mainContent": None}, False),
        ({"mainContent": "article"}, False),
        ({}, False),
        ("not a dict", False),
    ],
)
def test_whole_page(monkeypatch: pytest.MonkeyPatch, metadata: object, whole_page: bool) -> None:
    body = {"markdown": "# Hello", "metadata": metadata}
    _respond(monkeypatch, httpx.Response(200, json=body))
    assert fetch_markdown(ARTICLE.url, ENDPOINT).whole_page is whole_page


@pytest.mark.parametrize(
    ("multi_page", "reason"),
    [
        ({"complete": True, "stopReason": "no_next_page", "pages": ["a"]}, None),
        (
            {"complete": False, "stopReason": "max_pages", "pages": ["a"] * 10},
            "max_pages after 10 page(s)",
        ),
        ({"complete": False}, "unknown reason"),
        ({"stopReason": "max_pages"}, None),
        ("max_pages", None),
        (None, None),
    ],
)
def test_partial_reason(
    monkeypatch: pytest.MonkeyPatch, multi_page: object, reason: str | None
) -> None:
    body = {"markdown": "# Hello", "metadata": {"multiPage": multi_page}}
    _respond(monkeypatch, httpx.Response(200, json=body))
    result = fetch_markdown("https://example.com/", "https://w.example", multi_page=True)
    assert result.partial_reason == reason


def test_error_message_from_json_body(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"error": {"message": "Failed to fetch https://example.com/article: HTTP 403 Forbidden"}}
    message = _error_message(monkeypatch, httpx.Response(502, json=body))
    assert message == (
        "HTTP 502 Bad Gateway: Failed to fetch https://example.com/article: HTTP 403 Forbidden"
    )
    assert ENDPOINT not in message


def test_error_string_from_json_body(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _error_message(monkeypatch, httpx.Response(401, json={"error": "Unauthorized"}))
    assert message == "HTTP 401 Unauthorized: Unauthorized"


def test_error_from_text_body(monkeypatch: pytest.MonkeyPatch) -> None:
    body = "<html>\n  <title>Bad gateway</title>\n" + "x" * 300
    message = _error_message(monkeypatch, httpx.Response(502, text=body))
    assert message.startswith("HTTP 502 Bad Gateway: <html> <title>Bad gateway</title> xxx")
    assert message.endswith("...")
    assert len(message) < 250


def test_error_without_body(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _error_message(monkeypatch, httpx.Response(500))
    assert message == "HTTP 500 Internal Server Error"
