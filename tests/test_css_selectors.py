"""Check the [css_selectors] rules and how fetch uses them."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from chrome2foam.cli import app
from chrome2foam.database import get_session, init_db
from chrome2foam.filter_config import (
    DEFAULT_CONFIG_TEXT,
    load_rules,
    load_selectors,
    selector_for,
)
from chrome2foam.models import Article

URL = "https://example.com/article"
ARTICLE = "# Title\n\n" + "Text of the article. " * 10


def _config(tmp_path: Path, *lines: str) -> Path:
    path = tmp_path / "filter.ini"
    body = "".join(f"    {line}\n" for line in lines)
    path.write_text(f"[css_selectors]\npatterns =\n{body}", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "selector",
    ["#body", ".a > .b", 'div[data-x="1"]', "main:not(.ad)", "#a, #b", "a[href*='%20']"],
)
def test_selector_is_read_as_written(tmp_path: Path, selector: str) -> None:
    rules = load_selectors(_config(tmp_path, f"^https://example\\.com/   {selector}"))
    assert selector_for(URL, rules) == selector


def test_first_match_wins(tmp_path: Path) -> None:
    rules = load_selectors(
        _config(
            tmp_path,
            "# comment",
            r"^https://example\.com/blog/ .post",
            r"^https://([^/]+\.)?example\.com/ #main",
        )
    )
    assert selector_for("https://example.com/blog/1", rules) == ".post"
    assert selector_for("https://sub.example.com/blog/1", rules) == "#main"
    assert selector_for("https://example.org/", rules) is None


def test_missing_file_or_section(tmp_path: Path) -> None:
    assert load_selectors(tmp_path / "none.ini") == []
    path = tmp_path / "filter.ini"
    path.write_text("[url_exclude]\npatterns =\n    /login\n", encoding="utf-8")
    assert load_selectors(path) == []


def test_example_file_matches_the_built_in_text(tmp_path: Path) -> None:
    example = Path(__file__).parent.parent / "filter.ini.example"
    assert example.read_text(encoding="utf-8") == DEFAULT_CONFIG_TEXT
    assert load_selectors(example) == []
    assert load_rules(example)


def _fetch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: dict[str, object], *args: str
) -> tuple[dict[str, object], str, str, int]:
    """Run fetch for one article; return (payload, status, output, files saved)."""
    payloads: list[dict[str, object]] = []

    def post(url: str, *, json: dict[str, object], **_: object) -> httpx.Response:
        payloads.append(json)
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    db = tmp_path / "test.db"
    engine = init_db(db)
    with get_session(engine) as session:
        session.add(Article(url=URL, title="A", folder_path="Bar"))
        session.commit()
    out = tmp_path / "in"
    result = CliRunner().invoke(
        app, ["fetch", "--db", str(db), "--endpoint", "https://w.example", "-o", str(out), *args]
    )
    assert result.exit_code == 0, result.output
    with get_session(engine) as session:
        article = session.get(Article, URL)
        assert article is not None
        status = article.status
    engine.dispose()
    return payloads[0], status, result.output, len(list(out.rglob("*.md")))


def test_fetch_sends_the_selector(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = _config(tmp_path, "example #body")
    payload, status, _, saved = _fetch(
        monkeypatch, tmp_path, {"markdown": ARTICLE}, "--config", str(config)
    )
    assert payload == {
        "url": URL,
        "mainContent": True,
        "omitJsonLd": True,
        "cssSelector": "#body",
        "multiPage": True,
    }
    assert (status, saved) == ("FETCHED", 1)


def test_no_main_content_sends_only_the_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _config(tmp_path, "example #body")
    payload, _, _, _ = _fetch(
        monkeypatch,
        tmp_path,
        {"markdown": ARTICLE},
        *("--config", str(config), "--no-main-content"),
    )
    assert payload == {"url": URL}


@pytest.mark.parametrize(
    "markdown",
    [
        "",
        '---\ntags:\n  - "There is no text to tag, so please provide the text"\n---\n\n',
        "![A long description of an image that is not the article](https://example.com/a.png)",
    ],
)
def test_almost_empty_selection_is_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, markdown: str
) -> None:
    config = _config(tmp_path, "example #none")
    _, status, output, saved = _fetch(
        monkeypatch, tmp_path, {"markdown": markdown}, "--config", str(config)
    )
    assert (status, saved) == ("ERROR", 0)
    assert "'#none' left almost no text" in output


def test_short_article_without_a_selector_is_saved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    args = ("--config", str(tmp_path / "none.ini"))
    _, status, _, saved = _fetch(monkeypatch, tmp_path, {"markdown": "Short"}, *args)
    assert (status, saved) == ("FETCHED", 1)


def test_whole_page_is_listed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    body = json.loads('{"markdown": "Text", "metadata": {"mainContent": {"selector": null}}}')
    args = ("--config", str(tmp_path / "none.ini"))
    _, _, output, _ = _fetch(monkeypatch, tmp_path, body, *args)
    assert f"WHOLE PAGE saved {URL}" in output
    assert "whole page 1" in output


@pytest.mark.parametrize("line", ["example", "exa(mple #body"])
def test_invalid_rule_stops_fetch(tmp_path: Path, line: str) -> None:
    config = _config(tmp_path, line)
    result = CliRunner().invoke(
        app,
        ["fetch", "--endpoint", "https://w.example", "--db", str(tmp_path / "test.db")]
        + ["--config", str(config)],
    )
    assert result.exit_code == 1
    assert "Error:" in result.output
