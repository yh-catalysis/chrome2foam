"""Check that the endpoint's front matter joins chrome2foam's in a single block."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
import yaml

from chrome2foam import fetcher
from chrome2foam.cli import _saved_frontmatter
from chrome2foam.fetcher import save_markdown
from chrome2foam.frontmatter import split_frontmatter
from chrome2foam.models import Article

ARTICLE = Article(
    url="https://example.com/article",
    title='Bookmark "name": part 1',
    folder_path="Bookmarks Bar/Tech",
)
TODAY = date(2026, 1, 1)


@pytest.fixture(autouse=True)
def _fixed_today(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Date(date):
        @classmethod
        def today(cls) -> date:
            return TODAY

    monkeypatch.setattr(fetcher, "date", _Date)


def _save(tmp_path: Path, markdown: str) -> str:
    return save_markdown(ARTICLE, markdown, tmp_path).read_text(encoding="utf-8")


def _blocks(text: str) -> tuple[dict, str]:
    frontmatter, body = split_frontmatter(text)
    assert frontmatter is not None
    return frontmatter, body


def test_without_endpoint_frontmatter(tmp_path: Path) -> None:
    frontmatter, body = _blocks(_save(tmp_path, "# Hello\n"))
    assert frontmatter == {
        "title": 'Bookmark "name": part 1',
        "source": "https://example.com/article",
        "date": TODAY,
        "category": "Bookmarks Bar/Tech",
    }
    assert body == "\n# Hello\n"


def test_endpoint_frontmatter_joins_ours(tmp_path: Path) -> None:
    markdown = (
        "---\n"
        "description: About the article\n"
        "title: Page title - Site\n"
        "source: https://other.example/\n"
        "image: https://example.com/ogp.png\n"
        "tags:\n"
        '  - "タグ1"\n'
        "  - tag2\n"
        "---\n"
        "\n"
        "# Hello\n"
    )
    text = _save(tmp_path, markdown)
    frontmatter, body = _blocks(text)
    assert list(frontmatter) == [
        "title",
        "source",
        "date",
        "category",
        "description",
        "page_title",
        "image",
        "tags",
    ]
    assert frontmatter["title"] == 'Bookmark "name": part 1'
    assert frontmatter["source"] == "https://example.com/article"
    assert frontmatter["page_title"] == "Page title - Site"
    assert frontmatter["tags"] == ["タグ1", "tag2"]
    assert body == "\n# Hello\n"
    assert text.count("---") == 2
    assert "タグ1" in text  # not escaped as \u30bf...


def test_same_title_is_not_repeated(tmp_path: Path) -> None:
    markdown = f"---\ntitle: '{ARTICLE.title}'\n---\n# Hello\n"
    frontmatter, _ = _blocks(_save(tmp_path, markdown))
    assert "page_title" not in frontmatter


def test_empty_tags_are_kept(tmp_path: Path) -> None:
    text = _save(tmp_path, "---\ndescription: x\ntags: []\n---\n# Hello\n")
    frontmatter, _ = _blocks(text)
    assert frontmatter["tags"] == []
    assert "tags: []" in text


@pytest.mark.parametrize(
    "markdown",
    [
        "---\n\n# Heading\n\nSome text.\n\n---\n\nMore text.\n",
        "---\nJust a sentence after a rule.\n---\n",
        "---\n\nNo closing rule.\n",
        "---\n---\n",
        "---\n- a\n- b\n---\n",
        "---\nNot a key: [unclosed\n---\n",
    ],
)
def test_thematic_break_is_not_frontmatter(tmp_path: Path, markdown: str) -> None:
    text = _save(tmp_path, markdown)
    frontmatter, body = _blocks(text)
    assert list(frontmatter) == ["title", "source", "date", "category"]
    assert body == "\n" + markdown


def test_endpoint_block_that_is_not_yaml(tmp_path: Path) -> None:
    # Endpoints may write values as they are: ": " inside, several lines, odd characters.
    markdown = (
        "---\n"
        "description: Note: see below\n"
        "\n"
        "example.com\n"
        "title: #1 article - Site\n"
        "image: https://example.com/a.png\n"
        "tags:\n"
        '  - "tag: one"\n'
        "  - two\n"
        "note: bad \x82 byte\n"
        "---\n"
        "\n"
        "# Hello\n"
    )
    text = _save(tmp_path, markdown)
    frontmatter, body = _blocks(text)
    assert frontmatter["description"] == "Note: see below example.com"
    assert frontmatter["page_title"] == "#1 article - Site"
    assert frontmatter["image"] == "https://example.com/a.png"
    assert frontmatter["tags"] == ["tag: one", "two"]
    assert frontmatter["note"] == "bad \x82 byte"
    assert body == "\n# Hello\n"


def test_endpoint_title_starting_with_hash(tmp_path: Path) -> None:
    # Valid YAML, but YAML reads everything after "#" as a comment.
    markdown = "---\ntitle: #Python tips #beginner - Blog\nimage: https://example.com/a.png\n---\n"
    frontmatter, _ = _blocks(_save(tmp_path, markdown))
    assert frontmatter["page_title"] == "#Python tips #beginner - Blog"


def test_line_separator_in_values(tmp_path: Path) -> None:
    # U+2028 is a line break for str.splitlines(), but not for a Markdown file.
    article = Article(url="https://example.com/a", title="A\u2028B", folder_path="Bar")
    markdown = "---\ndescription: x\u2028y\nimage: i\n---\n\n# Hello\n"
    text = save_markdown(article, markdown, tmp_path).read_text(encoding="utf-8")
    frontmatter, body = _blocks(text)
    assert frontmatter["title"] == "A\u2028B"
    assert frontmatter["image"] == "i"
    assert body == "\n# Hello\n"


def test_line_endings_are_kept(tmp_path: Path) -> None:
    # On Windows, Path.write_text() would write "\r\n" for "\n" and "\r\r\n" for "\r\n".
    markdown = "---\ndescription: x\n---\n\n# Hello\r\n\r\nLF line\nCRLF line\r\n"
    path = save_markdown(ARTICLE, markdown, tmp_path)
    data = path.read_bytes()
    assert data.endswith(b"---\n\n# Hello\r\n\r\nLF line\nCRLF line\r\n")
    frontmatter_bytes = data[: data.index(b"\n---\n") + 5]
    assert b"\r" not in frontmatter_bytes


def test_dumped_yaml_round_trips() -> None:
    frontmatter, _ = split_frontmatter("---\ntitle: 'a: b'\nn: 1\n---\n")
    assert frontmatter == {"title": "a: b", "n": 1}
    assert yaml.safe_load(yaml.safe_dump(frontmatter)) == frontmatter


@pytest.mark.parametrize(
    "text",
    [
        '---\ntitle: "x"\nsource: "https://example.com/a"\n---\n',
        "---\ntitle: x\nsource: https://example.com/a\n---\n",
        # Older files: an unescaped quote in the title breaks the YAML.
        '---\ntitle: "say "hi""\nsource: "https://example.com/a"\n---\n',
    ],
)
def test_saved_frontmatter_source(text: str) -> None:
    frontmatter = _saved_frontmatter(text)
    assert frontmatter is not None
    assert frontmatter["source"] == "https://example.com/a"


def test_saved_frontmatter_without_source() -> None:
    assert _saved_frontmatter('---\ntitle: "x"\n---\n') is None
    assert _saved_frontmatter("# No front matter\n") is None


def test_body_hashtags_are_escaped(tmp_path: Path) -> None:
    text = _save(tmp_path, "# Title\n\nPosted with #news\n\n```\n#include <x>\n```\n")
    _, body = split_frontmatter(text)
    assert body == "\n# Title\n\nPosted with \\#news\n\n```\n#include <x>\n```\n"
