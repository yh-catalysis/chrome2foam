"""Read, merge and write YAML front matter at the start of a Markdown file."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

_DELIMITERS = ("---", "...")
_KEY_LINE = re.compile(r"^([A-Za-z_][\w-]*):(?:\s+(.*))?$")
_ITEM_LINE = re.compile(r"^\s*-\s+(.*)$")


def read_markdown(path: Path) -> str:
    """Read *path* without turning CRLF into LF.

    ``Path.read_text()`` takes ``newline`` only from Python 3.13, so ``open()`` is used.
    """
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def write_markdown(path: Path, text: str) -> None:
    """Write *text* to *path* as it is, without translating line endings."""
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def split_block(text: str) -> tuple[str, str] | None:
    """Split *text* into the raw text of its leading ``---`` block and the rest.

    Like Foam's parser, only a block that starts on the first line with ``---`` and
    ends with ``---`` (or ``...``) counts.  Returns None when there is no such block.
    The raw text is not parsed.
    """
    # Split on "\n" only: str.splitlines() also splits on characters such as
    # U+2028 that can appear inside a title.
    lines = text.split("\n")
    lines = [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])
    if not lines or lines[0].rstrip() != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].rstrip() in _DELIMITERS:
            return "".join(lines[1:i]), "".join(lines[i + 1 :])
    return None


def parse_block(raw: str) -> dict[str, Any] | None:
    """Parse the raw text of a block, or return None unless it is a non-empty mapping."""
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict) or not data:
        return None
    return data


def split_frontmatter(text: str) -> tuple[dict[str, Any] | None, str]:
    """Split *text* into its front matter and the rest.

    The leading ``---`` block (see :func:`split_block`) must also parse as a
    non-empty YAML mapping, so that Markdown starting with a thematic break
    (``---``) is not mistaken for front matter.  Returns ``(None, text)`` when
    there is no such block.
    """
    block = split_block(text)
    if block is None:
        return None, text
    raw, rest = block
    data = parse_block(raw)
    if data is None:
        return None, text
    return data, rest


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _parse_loose(text: str) -> dict[str, Any] | None:
    """Parse ``key: value`` lines whose values are not escaped for YAML.

    Lines up to the next ``key:`` line continue the value and are joined with a
    space; ``- item`` lines under a key with no value make a list.  The first line
    must be a ``key:`` line.
    """
    lines = text.split("\n")
    if not lines or not _KEY_LINE.match(lines[0]):
        return None
    data: dict[str, Any] = {}
    key = ""
    parts: list[str] = []
    items: list[str] = []

    def finish() -> None:
        if items:
            data[key] = items
        else:
            value = " ".join(parts)
            data[key] = _unquote(value) if value else None

    for line in lines:
        m = _KEY_LINE.match(line)
        if m:
            if key:
                finish()
            key, parts, items = m.group(1), [], []
            if m.group(2) and m.group(2).strip():
                parts.append(m.group(2).strip())
            continue
        item = _ITEM_LINE.match(line)
        if item and not parts:
            items.append(_unquote(item.group(1).strip()))
        elif line.strip():
            parts.append(line.strip())
    finish()
    return data


def split_endpoint_frontmatter(text: str) -> tuple[dict[str, Any] | None, str]:
    """Like :func:`split_frontmatter`, but also read blocks that are not valid YAML.

    Endpoints may write values as they are, e.g. a description containing ``: ``
    or spanning several lines, or a title starting with ``#`` that YAML reads as a
    comment.  Such a block is read with :func:`_parse_loose`.
    """
    block = split_block(text)
    if block is None:
        return None, text
    raw, rest = block
    data = parse_block(raw)
    if data is None:
        data = None if is_yaml(raw) else _parse_loose(raw)
    else:
        loose = _parse_loose(raw)
        if loose is not None and any(
            value is None and isinstance(loose.get(key), str) for key, value in data.items()
        ):
            data = loose
    if data is None:
        return None, text
    return data, rest


def is_yaml(raw: str) -> bool:
    """Return whether *raw* parses as YAML at all."""
    try:
        yaml.safe_load(raw)
    except yaml.YAMLError:
        return False
    return True


def merge_frontmatter(ours: dict[str, Any], theirs: dict[str, Any]) -> dict[str, Any]:
    """Add the keys of *theirs* after the keys of *ours*.

    The values of *ours* win.  A different ``title`` in *theirs* is kept as
    ``page_title``, unless *theirs* already has that key.
    """
    merged = dict(ours)
    for key, value in theirs.items():
        if key not in merged:
            merged[key] = value
        elif key == "title" and value != merged[key] and "page_title" not in theirs:
            merged["page_title"] = value
    return merged


def dump_frontmatter(data: dict[str, Any]) -> str:
    """Return *data* as a front matter block followed by a blank line."""
    body = yaml.safe_dump(
        data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=1_000_000,
    )
    return f"---\n{body}---\n\n"
