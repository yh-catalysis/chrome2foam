"""Bring files saved by older versions up to date."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import yaml

from chrome2foam.frontmatter import (
    dump_frontmatter,
    is_yaml,
    merge_frontmatter,
    parse_block,
    split_block,
    split_endpoint_frontmatter,
)
from chrome2foam.hashtags import escape_hashtags

# Older versions wrote these lines verbatim, without escaping quotes in the values.
_LEGACY_LINE = re.compile(r'^(title|source|category): "(.*)"$|^(date): (\d{4}-\d{2}-\d{2})$')


class UnreadableFrontmatterError(Exception):
    """The file starts with a ``---`` block that is neither valid YAML nor the legacy format."""


@dataclass
class Migration:
    """The result of migrating one file."""

    text: str
    changes: list[str] = field(default_factory=list)


def _parse_legacy(raw: str) -> dict[str, Any] | None:
    """Parse the block older versions wrote, which may not be valid YAML.

    The four lines older versions wrote are read with a pattern.  Other tools may
    have added keys such as ``tags`` to the block since; the remaining lines are
    read as YAML and their keys added after the four.  Returns None when the
    remaining lines are not a YAML mapping either.
    """
    data: dict[str, Any] = {}
    others: list[str] = []
    # Split on "\n" only: a title may contain U+2028, which str.splitlines() splits on.
    for line in raw.split("\n"):
        m = _LEGACY_LINE.match(line.rstrip())
        if not m:
            others.append(line)
        elif m.group(1):
            data[m.group(1)] = m.group(2)
        else:
            data["date"] = date.fromisoformat(m.group(4))
    if "source" not in data:
        return None
    try:
        extra = yaml.safe_load("\n".join(others))
    except yaml.YAMLError:
        return None
    if extra is None:
        return data
    if not isinstance(extra, dict):
        return None
    return {**data, **{k: v for k, v in extra.items() if k not in data}}


def _insert_after(data: dict[str, Any], after: str, key: str, value: Any) -> dict[str, Any]:
    if after not in data:
        return {**data, key: value}
    result: dict[str, Any] = {}
    for k, v in data.items():
        result[k] = v
        if k == after:
            result[key] = value
    return result


def migrate_text(text: str, bookmarked: dict[str, date]) -> Migration:
    """Return *text* with its front matter brought up to date.

    - A second block right after the first one (only blank lines between) is
      merged into the first, as ``fetch`` does for new files.  It is read like
      the endpoint's block in ``fetch``, so values not escaped for YAML are kept.
    - ``bookmarked`` is added from *bookmarked* (``source`` URL to date) when missing.
    - Hashtags in the body that Foam would read as tags are escaped, as ``fetch`` does.

    Text without a leading ``---`` block is returned unchanged.  Raises
    :class:`UnreadableFrontmatterError` when the leading block cannot be read.
    """
    block = split_block(text)
    if block is None:
        return Migration(text)
    raw, rest = block
    frontmatter = parse_block(raw)
    changes: list[str] = []
    if frontmatter is None:
        frontmatter = _parse_legacy(raw)
        if frontmatter is None:
            if is_yaml(raw):
                # Valid YAML but not a mapping: a thematic break, not front matter.
                return Migration(text)
            raise UnreadableFrontmatterError
        changes.append("rewrote the legacy front matter as YAML")

    body = rest.lstrip("\r\n")
    second_data, after_second = split_endpoint_frontmatter(body)
    if second_data is not None:
        frontmatter = merge_frontmatter(frontmatter, second_data)
        body = after_second.lstrip("\r\n")
        changes.append(f"merged the second block ({', '.join(map(str, second_data))})")

    source = frontmatter.get("source")
    if "bookmarked" not in frontmatter and isinstance(source, str) and source in bookmarked:
        frontmatter = _insert_after(frontmatter, "date", "bookmarked", bookmarked[source])
        changes.append(f"added bookmarked: {bookmarked[source].isoformat()}")

    escaped_body, escaped = escape_hashtags(body)
    if not escaped:
        if not changes:
            return Migration(text)
        return Migration(dump_frontmatter(frontmatter) + body, changes)
    if not changes:
        # Only the body changes: keep the front matter as it was written.
        return Migration(
            text[: len(text) - len(body)] + escaped_body,
            [f"escaped {escaped} hashtags in the body"],
        )
    changes.append(f"escaped {escaped} hashtags in the body")
    return Migration(dump_frontmatter(frontmatter) + escaped_body, changes)
