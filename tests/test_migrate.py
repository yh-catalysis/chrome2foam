"""Check that migrate brings files saved by older versions up to date."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chrome2foam.cli import app
from chrome2foam.database import get_session, init_db
from chrome2foam.frontmatter import split_frontmatter
from chrome2foam.migrate import UnreadableFrontmatterError, migrate_text
from chrome2foam.models import Article

SOURCE = "https://example.com/article"
BOOKMARKED = {SOURCE: date(2025, 4, 1)}

# What older versions wrote: chrome2foam's block, then the endpoint's block.
TWO_BLOCKS = f"""---
title: "Bookmark"
source: "{SOURCE}"
date: 2026-01-01
category: "Bar"
---

---
description: About: more

second line
title: #Page title
tags:
  - "タグ1"
---

# Hello
"""


def test_merges_second_block_and_adds_bookmarked() -> None:
    result = migrate_text(TWO_BLOCKS, BOOKMARKED)
    frontmatter, body = split_frontmatter(result.text)
    assert frontmatter == {
        "title": "Bookmark",
        "source": SOURCE,
        "date": date(2026, 1, 1),
        "bookmarked": date(2025, 4, 1),
        "category": "Bar",
        "description": "About: more second line",
        "page_title": "#Page title",
        "tags": ["タグ1"],
    }
    assert body == "\n# Hello\n"
    assert result.changes == [
        "merged the second block (description, title, tags)",
        "added bookmarked: 2025-04-01",
    ]


def test_migrated_text_is_stable() -> None:
    once = migrate_text(TWO_BLOCKS, BOOKMARKED).text
    again = migrate_text(once, BOOKMARKED)
    assert again.changes == []
    assert again.text == once


def test_without_db_date_only_merges() -> None:
    result = migrate_text(TWO_BLOCKS, {})
    frontmatter, _ = split_frontmatter(result.text)
    assert frontmatter is not None
    assert "bookmarked" not in frontmatter
    assert frontmatter["tags"] == ["タグ1"]


def test_existing_bookmarked_is_kept() -> None:
    text = f"---\ntitle: A\nsource: {SOURCE}\nbookmarked: 2020-01-01\n---\n\n# Hello\n"
    assert migrate_text(text, BOOKMARKED).changes == []


@pytest.mark.parametrize(
    "text",
    [
        "# No front matter\n",
        "---\n\n# Starts with a rule\n\n---\n",
        f"---\ntitle: A\nsource: {SOURCE}\n---\n\n---\n\nA rule, not a block.\n",
    ],
)
def test_unchanged(text: str) -> None:
    result = migrate_text(text, {})
    assert result.changes == []
    assert result.text == text


def test_escapes_body_hashtags_and_keeps_front_matter() -> None:
    text = f"---\ntitle:   A\nsource: {SOURCE}\nbookmarked: 2020-01-01\n---\n\nSee #a and #b\n"
    result = migrate_text(text, {})
    assert result.text == text.replace("#a and #b", "\\#a and \\#b")
    assert result.changes == ["escaped 2 hashtags in the body"]
    assert migrate_text(result.text, {}).changes == []


def test_escapes_body_hashtags_with_other_changes() -> None:
    result = migrate_text(TWO_BLOCKS + "\nPosted with #news\n", BOOKMARKED)
    _, body = split_frontmatter(result.text)
    assert body == "\n# Hello\n\nPosted with \\#news\n"
    assert result.changes[-1] == "escaped 1 hashtags in the body"


def test_legacy_block_with_quotes_in_title() -> None:
    text = (
        f'---\ntitle: "Say "hi":\u2028now"\nsource: "{SOURCE}"\n'
        'date: 2026-01-01\ncategory: "Bar"\n---\n\nBody\n'
    )
    result = migrate_text(text, {})
    frontmatter, body = split_frontmatter(result.text)
    assert frontmatter == {
        "title": 'Say "hi":\u2028now',
        "source": SOURCE,
        "date": date(2026, 1, 1),
        "category": "Bar",
    }
    assert body == "\nBody\n"
    assert result.changes == ["rewrote the legacy front matter as YAML"]


LEGACY_WITH_TAGS = (
    f'---\ntitle: "The "quoted" title"\nsource: "{SOURCE}"\ndate: 2026-01-01\n'
    'category: "Bar"\ntags:\n  - tag1\n  - tag2\n---\n\n'
)


def test_legacy_block_with_added_keys() -> None:
    text = LEGACY_WITH_TAGS + "---\ndescription: About\n---\n\n# Hello\n"
    result = migrate_text(text, BOOKMARKED)
    frontmatter, body = split_frontmatter(result.text)
    assert frontmatter == {
        "title": 'The "quoted" title',
        "source": SOURCE,
        "date": date(2026, 1, 1),
        "bookmarked": date(2025, 4, 1),
        "category": "Bar",
        "tags": ["tag1", "tag2"],
        "description": "About",
    }
    assert body == "\n# Hello\n"
    assert migrate_text(result.text, BOOKMARKED).changes == []


def test_legacy_block_with_unreadable_added_keys() -> None:
    text = f'---\ntitle: "A "B""\nsource: "{SOURCE}"\nnote: [unclosed\n---\n'
    with pytest.raises(UnreadableFrontmatterError):
        migrate_text(text, {})


def test_unreadable_block() -> None:
    with pytest.raises(UnreadableFrontmatterError):
        migrate_text("---\ntitle: [unclosed\nother: x\n---\n", {})


def test_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    engine = init_db("chrome2foam.db")
    with get_session(engine) as session:
        session.add(
            Article(
                url=SOURCE,
                title="Bookmark",
                folder_path="Bar",
                status="FETCHED",
                bookmarked_at=datetime(2025, 4, 1, 12, 0, 0),
            )
        )
        session.commit()
    engine.dispose()

    inbox = Path("inbox/Bar")
    inbox.mkdir(parents=True)
    (inbox / "old.md").write_text(TWO_BLOCKS, encoding="utf-8")
    (inbox / "plain.md").write_text("# No front matter\n", encoding="utf-8")
    (inbox / "broken.md").write_text("---\nkey: [unclosed\n---\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["migrate", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "Would update 1 files (1 unchanged, 1 skipped)." in result.output
    assert (inbox / "old.md").read_text(encoding="utf-8") == TWO_BLOCKS

    result = CliRunner().invoke(app, ["migrate"])
    assert result.exit_code == 0, result.output
    assert "Updated 1 files (1 unchanged, 1 skipped)." in result.output
    migrated = (inbox / "old.md").read_text(encoding="utf-8")
    assert migrated.count("---") == 2
    assert "\nbookmarked: 2025-04-01\n" in migrated
    assert (inbox / "plain.md").read_text(encoding="utf-8") == "# No front matter\n"


def test_cli_keeps_crlf_in_body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    inbox = Path("inbox")
    inbox.mkdir()
    body = '# Hello\r\n\r\n```json\r\n{"a": 1}\r\n```\r\nlast line\n'
    path = inbox / "crlf.md"
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(f"---\ntitle: A\nsource: {SOURCE}\n---\n\n---\ndescription: x\n---\n\n{body}")

    result = CliRunner().invoke(app, ["migrate"])
    assert result.exit_code == 0, result.output
    assert "Updated 1 files" in result.output
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()
    assert text.endswith("\n" + body)
    assert text.count("\r\n") == body.count("\r\n")
