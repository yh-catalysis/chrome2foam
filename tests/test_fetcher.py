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
        fetch_markdown(ARTICLE, ENDPOINT)
    return str(excinfo.value)


def test_returns_markdown(monkeypatch: pytest.MonkeyPatch) -> None:
    _respond(monkeypatch, httpx.Response(200, json={"markdown": "# Hello"}))
    assert fetch_markdown(ARTICLE, ENDPOINT) == "# Hello"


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
