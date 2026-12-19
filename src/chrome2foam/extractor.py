"""Parse Chrome Bookmarks JSON and yield one dict per bookmark."""

from __future__ import annotations

import json
from collections.abc import Generator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

# Chrome stores times as microseconds since 1601-01-01 UTC (the Windows epoch).
_CHROME_EPOCH = datetime(1601, 1, 1)


def chrome_time(value: object) -> datetime | None:
    """Convert a Chrome timestamp to a naive UTC datetime, or None if it is missing or 0."""
    try:
        micros = int(str(value))
    except ValueError:
        return None
    if micros <= 0:
        return None
    try:
        return _CHROME_EPOCH + timedelta(microseconds=micros)
    except OverflowError:
        return None


def parse_bookmarks(path: str | Path) -> Generator[dict[str, Any], None, None]:
    """Read a Chrome *Bookmarks* JSON file and yield bookmark dicts.

    Each yielded dict has keys: ``url``, ``title``, ``folder_path`` and
    ``bookmarked_at`` (naive UTC datetime, or None when Chrome has no time).
    """
    with open(path, encoding="utf-8") as f:
        data = json.load(f)

    roots = data.get("roots", {})
    for _root_name, root_node in roots.items():
        if not isinstance(root_node, dict):
            continue
        yield from _walk(root_node, parts=[])


def _walk(
    node: dict,
    parts: list[str],
) -> Generator[dict[str, Any], None, None]:
    """Recursively walk a bookmark node tree."""
    node_type = node.get("type")

    if node_type == "url":
        yield {
            "url": node["url"],
            "title": node.get("name", ""),
            "folder_path": "/".join(parts),
            "bookmarked_at": chrome_time(node.get("date_added")),
        }
    elif node_type == "folder":
        folder_name = node.get("name", "")
        children = node.get("children", [])
        for child in children:
            yield from _walk(child, parts + [folder_name])
