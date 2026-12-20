"""Escape the ``#`` in a note's body that Foam would read as a tag.

Foam reads a tag from the text of a note: a ``#`` at the start of a line or
after a space, followed by a letter (digits may come first).  Code, HTML, headings'
own ``#`` and an escaped ``\\#`` are not tags, and ``\\#word`` shows as
``#word`` in the preview.
"""

from __future__ import annotations

import re
from itertools import groupby

_FENCE_OPEN = re.compile(r"^[ \t>]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+)*(`{3,}|~{3,})")
_LINE = re.compile(r"[^\n]*\n|[^\n]+")
_BLANK = re.compile(r"^\s*$")
_HTML_BLOCK_TAGS = (
    "address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|"
    "details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|"
    "h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol|"
    "optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|th|thead|title|tr|"
    "track|ul"
)
# CommonMark's HTML blocks: the pattern of the first line and of the last one.
_HTML_BLOCKS = [
    (
        re.compile(r"^ {0,3}<(?:script|pre|style|textarea)(?:[\s>]|$)", re.IGNORECASE),
        re.compile(r"</(?:script|pre|style|textarea)>", re.IGNORECASE),
    ),
    (re.compile(r"^ {0,3}<!--"), re.compile(r"--!?>")),
    (re.compile(r"^ {0,3}<\?"), re.compile(r"\?>")),
    (re.compile(r"^ {0,3}<![A-Za-z]"), re.compile(r">")),
    (re.compile(r"^ {0,3}<!\[CDATA\["), re.compile(r"\]\]>")),
    (re.compile(rf"^ {{0,3}}</?(?:{_HTML_BLOCK_TAGS})(?:[\s/>]|$)", re.IGNORECASE), _BLANK),
]
# Any other tag alone on its line starts an HTML block, but not inside a paragraph.
_HTML_LONE_TAG = re.compile(
    r"^ {0,3}(?:<[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>|</[A-Za-z][A-Za-z0-9-]*\s*>)\s*$"
)
_LIST_ITEM = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])(?:[ \t]|$)")
# Code spans and HTML tags, where a backslash would be shown as it is.
_PROTECTED = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)|<[A-Za-z/!?][^<>]*>", re.DOTALL)
# At the start of a line, after a space, or where a text node may start (after
# an inline element or the opening of a link's text); followed by what Foam's
# tag pattern starts with.
_HASHTAG = re.compile(
    r"(?<![^\s*_~)[\]>`])#(?=\d*(?:[^\W\d]|[/-]|[\u2600-\u27bf\U0001f000-\U0001faff]))"
)


def _indent(line: str) -> int:
    width = 0
    for ch in line:
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += 4 - width % 4
        else:
            break
    return width


def _fence_end(fence: str) -> re.Pattern[str]:
    return re.compile(rf"^[ \t>]*{re.escape(fence[0])}{{{len(fence)},}}[ \t]*\r?$")


def _block_start(line: str, after_break: bool) -> tuple[bool, re.Pattern[str] | None]:
    """Tell whether *line* starts a fenced code block or an HTML block.

    Also returns the pattern of the line that ends the block, or None when the
    block ends on *line* itself.
    """
    opening = _FENCE_OPEN.match(line)
    if opening:
        return True, _fence_end(opening.group(1))
    for start, end in _HTML_BLOCKS:
        if start.match(line):
            return True, None if end.search(line) else end
    if after_break and _HTML_LONE_TAG.match(line):
        return True, _BLANK
    return False, None


def _escape_text(text: str) -> tuple[str, int]:
    protected = [m.span() for m in _PROTECTED.finditer(text)]
    parts: list[str] = []
    count = 0
    last = 0
    for m in _HASHTAG.finditer(text):
        pos = m.start()
        if any(start <= pos < end for start, end in protected):
            continue
        parts.append(text[last:pos])
        parts.append("\\")
        last = pos
        count += 1
    parts.append(text[last:])
    return "".join(parts), count


def _is_text(lines: list[str]) -> list[bool]:
    """Tell, for each line, whether it may hold text (``False`` for code, HTML and blank lines)."""
    result: list[bool] = []
    block_end: re.Pattern[str] | None = None
    in_list = False
    after_break = True  # An indented code block cannot interrupt a paragraph.
    in_indented_code = False
    for line in lines:
        if block_end is not None:
            if block_end.search(line):
                block_end = None
            result.append(False)
            continue
        starts, block_end = _block_start(line, after_break)
        if starts or not line.strip():
            result.append(False)
            in_indented_code = in_indented_code and not starts
            after_break = True
            continue
        indent = _indent(line)
        in_indented_code = indent >= 4 and (in_indented_code or (after_break and not in_list))
        result.append(not in_indented_code)
        if not in_indented_code:
            if _LIST_ITEM.match(line):
                in_list = True
            elif indent < 4 and after_break:
                in_list = False
        after_break = False
    return result


def escape_hashtags(body: str) -> tuple[str, int]:
    """Return *body* with ``\\`` put before each ``#`` Foam would read as a tag, and their count.

    Fenced and indented code blocks, HTML blocks, code spans and HTML tags are
    left as they are.  Line endings are kept, and escaping the result again changes nothing.
    """
    # Split on "\n" only: str.splitlines() also splits on U+2028 and the like.
    lines = _LINE.findall(body)
    out: list[str] = []
    count = 0
    # A code span cannot cross a blank line, so the text is escaped a paragraph at a time.
    for is_text, group in groupby(
        zip(lines, _is_text(lines), strict=True), key=lambda pair: pair[1]
    ):
        chunk = "".join(line for line, _ in group)
        if is_text:
            chunk, n = _escape_text(chunk)
            count += n
        out.append(chunk)
    return "".join(out), count
