"""Check that hashtags Foam would read as tags are escaped, and nothing else."""

from __future__ import annotations

import pytest

from chrome2foam.hashtags import escape_hashtags


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Posted with #news today\n", "Posted with \\#news today\n"),
        ("#tag at the start\n", "\\#tag at the start\n"),
        ("## Heading with #tag\n", "## Heading with \\#tag\n"),
        (
            "See [#tag](https://example.com/tags/tag)\n",
            "See [\\#tag](https://example.com/tags/tag)\n",
        ),
        ("*em*#a _u_#b ~~s~~#c\n", "*em*\\#a _u_\\#b ~~s~~\\#c\n"),
        ("#1a #日本語 #🚀 #/path #-x #_u\n", "\\#1a \\#日本語 \\#🚀 \\#/path \\#-x \\#_u\n"),
        ("| a | #t |\n|---|---|\n", "| a | \\#t |\n|---|---|\n"),
        ("> quoted #q\n", "> quoted \\#q\n"),
        (
            "- item #a\n    - nested #b\n\n      more #c\n",
            "- item \\#a\n    - nested \\#b\n\n      more \\#c\n",
        ),
        ("text\n    #lazy continuation\n", "text\n    \\#lazy continuation\n"),
        ("line\r\nnext #crlf\r\n", "line\r\nnext \\#crlf\r\n"),
        ("foo\u2028#bar\n", "foo\u2028\\#bar\n"),
    ],
)
def test_escapes(body: str, expected: str) -> None:
    escaped, count = escape_hashtags(body)
    assert escaped == expected
    assert count == expected.count("\\#")


@pytest.mark.parametrize(
    "body",
    [
        "# Heading\n\n## Title ##\n",
        "#1 #> # and C# and a#b\n",
        "Escaped \\#tag\n",
        "Code `#tag` and ``a ` #b``\n",
        "```\n#include <stdio.h>\n```\n",
        "~~~sh\n# comment #x\n~~~\n",
        "> ```\n> #in quote\n> ```\n",
        "- item\n\n  ```\n  #in list\n  ```\n",
        "    #indented code\n",
        "para\n\n    #indented code\n\n    #still code\n",
        '<img alt="a #b"> and <https://example.com/#anchor>\n',
        "https://example.com/page#section\n",
    ],
)
def test_leaves_unchanged(body: str) -> None:
    assert escape_hashtags(body) == (body, 0)


def test_code_block_does_not_hide_later_text() -> None:
    body = "```\n#x\n```\n\nafter #y\n"
    assert escape_hashtags(body) == ("```\n#x\n```\n\nafter \\#y\n", 1)


def test_escaping_twice_changes_nothing() -> None:
    once, _ = escape_hashtags("a #b [#c](u) *d*#e\n")
    assert escape_hashtags(once) == (once, 0)


@pytest.mark.parametrize(
    "body",
    [
        "<style>\nbody {\n    color: #fff;\n}\n</style>\n",
        "<!--\n#comment\n-->\n",
        "<div>\n#in html\n</div>\n",
        "<custom-tag>\n#in html\n",
    ],
)
def test_leaves_html_blocks_unchanged(body: str) -> None:
    assert escape_hashtags(body) == (body, 0)


def test_html_block_ends() -> None:
    body = "<style>\n#x {}\n</style>\nafter #a\n\n<div>\n#y\n\nafter #b\n<!-- #z -->\nafter #c\n"
    escaped, count = escape_hashtags(body)
    assert count == 3
    assert "#x" in escaped and "#y" in escaped and "#z" in escaped
    assert "\\#a" in escaped and "\\#b" in escaped and "\\#c" in escaped


def test_lone_tag_does_not_interrupt_paragraph() -> None:
    assert escape_hashtags("text\n<span>\n#tag\n") == ("text\n<span>\n\\#tag\n", 1)
