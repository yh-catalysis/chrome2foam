"""Fetch Markdown via Cloudflare Workers API and save to disk."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import httpx

from chrome2foam.models import Article

_MAX_REASON_CHARS = 200


class FetchError(Exception):
    """The endpoint answered with a non-2xx status."""


def _error_reason(resp: httpx.Response) -> str:
    """Return the reason the endpoint gave in its body, or the start of the body."""
    try:
        error = resp.json()["error"]
    except (ValueError, KeyError, TypeError):
        error = None
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        reason = error["message"]
    elif isinstance(error, str):
        reason = error
    else:
        reason = resp.text
    reason = " ".join(reason.split())
    if len(reason) > _MAX_REASON_CHARS:
        reason = reason[:_MAX_REASON_CHARS] + "..."
    return reason


def fetch_markdown(
    article: Article, endpoint: str, secret: str | None = None, timeout: float = 30.0
) -> str:
    """POST *article.url* to the Cloudflare Workers *endpoint* and return Markdown text."""
    headers: dict[str, str] = {}
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    resp = httpx.post(
        endpoint,
        json={"url": article.url},
        headers=headers,
        timeout=timeout,
    )
    if not resp.is_success:
        status = f"HTTP {resp.status_code} {resp.reason_phrase}".rstrip()
        reason = _error_reason(resp)
        raise FetchError(f"{status}: {reason}" if reason else status)
    try:
        return resp.json()["markdown"]
    except (ValueError, KeyError):
        return resp.text


def build_frontmatter(article: Article) -> str:
    """Return a YAML front-matter block for *article*."""
    today = date.today().isoformat()
    return (
        "---\n"
        f'title: "{article.title}"\n'
        f'source: "{article.url}"\n'
        f"date: {today}\n"
        f'category: "{article.folder_path}"\n'
        "---\n\n"
    )


def sanitize_filename(name: str, max_bytes: int = 180) -> str:
    """Replace characters that are invalid in filenames, capped at max_bytes UTF-8 bytes.

    The default of 180 leaves adequate room for a YYYY-MM-DD- date prefix (11 bytes)
    and a .md suffix (3 bytes) within the 255-byte Linux filename limit.
    Japanese/CJK characters are 3 bytes each, so 180 bytes ~ 60 CJK chars.
    """
    name = re.sub(r'[\\/*?:"<>|]', "_", name)
    name = name.strip(". ")
    encoded = name.encode("utf-8")
    if len(encoded) > max_bytes:
        name = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return name or "untitled"


def sanitize_dirname(name: str) -> str:
    """Replace characters that are invalid in directory names (Windows-forbidden set).

    Strips ``\\ : * ? " < > |`` so each folder_path segment can be used as a real
    directory name on all major OS.  Empty segments (e.g. trailing slash) are kept
    as-is and filtered out by the caller.
    """
    name = re.sub(r'[\\:*?"<>|]', "_", name)
    return name.strip()


def save_markdown(
    article: Article,
    markdown_body: str,
    output_dir: str | Path,
) -> Path:
    """Write Markdown with front-matter to a subdirectory mirroring *article.folder_path*.

    Given ``folder_path = "Bookmarks Bar/Tech/Python"`` and ``output_dir = "./inbox"``,
    the file is written to ``./inbox/Bookmarks Bar/Tech/Python/<date>-<title>.md``.
    """
    output_dir = Path(output_dir)

    # Build subdirectory from folder_path segments
    if article.folder_path:
        segments = [sanitize_dirname(seg) for seg in article.folder_path.split("/")]
        segments = [s for s in segments if s]  # drop empty segments
        dest_dir = output_dir.joinpath(*segments) if segments else output_dir
    else:
        dest_dir = output_dir

    dest_dir.mkdir(parents=True, exist_ok=True)

    today = date.today().isoformat()
    safe_title = sanitize_filename(article.title)
    filename = f"{today}-{safe_title}.md"

    content = build_frontmatter(article) + markdown_body
    dest = dest_dir / filename
    dest.write_text(content, encoding="utf-8")
    return dest
