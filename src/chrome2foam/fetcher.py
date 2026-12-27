"""Fetch Markdown via Cloudflare Workers API and save to disk."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from chrome2foam.frontmatter import (
    dump_frontmatter,
    merge_frontmatter,
    split_endpoint_frontmatter,
    write_markdown,
)
from chrome2foam.hashtags import escape_hashtags
from chrome2foam.models import Article

_MAX_REASON_CHARS = 200
_TIMEOUT = 30.0
# The endpoint reads several pages before it answers.
_MULTI_PAGE_TIMEOUT = 90.0
# The reason the endpoint gives when the source site answered with a non-2xx status.
_SOURCE_STATUS = re.compile(r"^Failed to fetch \S+: HTTP (\d{3})\b")
_GONE_STATUSES = frozenset({404, 410})
# With a CSS selector, fewer characters than this mean that it missed the article.
_MIN_SELECTED_CHARS = 50
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_TARGET = re.compile(r"\]\([^)]*\)")


class FetchError(Exception):
    """The endpoint answered with a non-2xx status.

    ``status_code`` is the endpoint's status.  ``source_status_code`` is the
    status of the source site, when the reason in the body names it.
    """

    def __init__(
        self, message: str, status_code: int, source_status_code: int | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.source_status_code = source_status_code

    @property
    def gone(self) -> bool:
        """Whether the source site says the page no longer exists (404 or 410)."""
        return self.source_status_code in _GONE_STATUSES


def _partial_reason(body: object) -> str | None:
    """Return why ``metadata.multiPage`` is not complete; None when it is, or is absent."""
    multi_page = _metadata(body, "multiPage")
    if multi_page is None or multi_page.get("complete") is not False:
        return None
    details = [multi_page.get("stopReason"), multi_page.get("error")]
    reason = ": ".join(_shorten(d) for d in details if isinstance(d, str)) or "unknown reason"
    pages = multi_page.get("pages")
    return f"{reason} after {len(pages)} page(s)" if isinstance(pages, list) else reason


class EmptySelectionError(Exception):
    """The endpoint returned almost no text for the configured CSS selector."""


def _source_status(reason: str) -> int | None:
    m = _SOURCE_STATUS.match(reason)
    return int(m.group(1)) if m else None


def _error_reason(resp: httpx.Response) -> str:
    """Return the reason the endpoint gave in its body, or the whole body."""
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
    return reason


def _shorten(reason: str) -> str:
    """Put *reason* on one line and cut it to _MAX_REASON_CHARS."""
    reason = " ".join(reason.split())
    if len(reason) > _MAX_REASON_CHARS:
        reason = reason[:_MAX_REASON_CHARS] + "..."
    return reason


@dataclass
class FetchResult:
    """What the endpoint returned for one article."""

    markdown: str
    # metadata.tags.status from the endpoint ("ok", "empty", "failed"), or None
    # when the endpoint does not report on tags.
    tag_status: str | None = None
    tag_error: str | None = None
    # Whether the endpoint found no main content and converted the whole page.
    whole_page: bool = False
    # Why the endpoint stopped before the last page of the article, or None.
    partial_reason: str | None = None


def _metadata(body: object, key: str) -> dict[str, Any] | None:
    """Return the object at ``metadata.<key>`` in the response body, or None."""
    metadata = body.get("metadata") if isinstance(body, dict) else None
    value = metadata.get(key) if isinstance(metadata, dict) else None
    return value if isinstance(value, dict) else None


def _tag_report(body: object) -> tuple[str | None, str | None]:
    """Return (status, error) from ``metadata.tags`` in the response body."""
    tags = _metadata(body, "tags")
    if tags is None or not isinstance(tags.get("status"), str):
        return None, None
    error = tags.get("error")
    return tags["status"], _shorten(error) if isinstance(error, str) else None


def _is_whole_page(body: object) -> bool:
    """Whether ``metadata.mainContent.selector`` is there and is null."""
    main_content = _metadata(body, "mainContent")
    return (
        main_content is not None and "selector" in main_content and main_content["selector"] is None
    )


def _check_selection(markdown: str, css_selector: str) -> None:
    """Raise EmptySelectionError if *css_selector* left almost no text in *markdown*.

    An endpoint may answer with success and an empty body when no element
    matches, and even tag that empty body, so the front matter does not count.
    """
    _, body = split_endpoint_frontmatter(markdown)
    text = _LINK_TARGET.sub("", _IMAGE.sub("", body))
    chars = len("".join(text.split()))
    if chars < _MIN_SELECTED_CHARS:
        raise EmptySelectionError(
            f"CSS selector {css_selector!r} left almost no text ({chars} characters)"
        )


def fetch_markdown(
    url: str,
    endpoint: str,
    secret: str | None = None,
    *,
    main_content: bool = True,
    css_selector: str | None = None,
    multi_page: bool = False,
) -> FetchResult:
    """POST *url* to the Cloudflare Workers *endpoint* and return its Markdown.

    Takes the URL rather than the Article, so that it can run in a worker thread
    without touching the DB session.  With *main_content*, the endpoint is asked
    to leave out the menus and lists around the article, and the JSON-LD of the page.
    *css_selector* names the element to convert; raises EmptySelectionError when it
    holds almost no text.
    With *multi_page*, the endpoint is asked to join the pages of an article.
    """
    payload: dict[str, Any] = {"url": url}
    if main_content:
        payload["mainContent"] = True
        payload["omitJsonLd"] = True
    if css_selector:
        payload["cssSelector"] = css_selector
    if multi_page:
        payload["multiPage"] = True
    headers: dict[str, str] = {}
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    resp = httpx.post(
        endpoint,
        json=payload,
        headers=headers,
        timeout=_MULTI_PAGE_TIMEOUT if multi_page else _TIMEOUT,
    )
    if not resp.is_success:
        status = f"HTTP {resp.status_code} {resp.reason_phrase}".rstrip()
        full_reason = _error_reason(resp)
        reason = _shorten(full_reason)
        raise FetchError(
            f"{status}: {reason}" if reason else status,
            resp.status_code,
            _source_status(" ".join(full_reason.split())),
        )
    try:
        body = resp.json()
        markdown = body["markdown"]
    except (ValueError, KeyError, TypeError):
        body, markdown = None, resp.text
    if css_selector:
        _check_selection(markdown, css_selector)
    tag_status, tag_error = _tag_report(body)
    return FetchResult(markdown, tag_status, tag_error, _is_whole_page(body), _partial_reason(body))


def local_date(utc: datetime) -> date:
    """Return the local calendar date of a naive UTC datetime."""
    return utc.replace(tzinfo=timezone.utc).astimezone().date()


def build_frontmatter(article: Article) -> dict[str, Any]:
    """Return the front matter chrome2foam writes for *article*.

    ``date`` is the day the article was fetched; ``bookmarked`` is the day the
    bookmark was added in Chrome, omitted when Chrome has no time for it.
    """
    frontmatter: dict[str, Any] = {
        "title": article.title,
        "source": article.url,
        "date": date.today(),
    }
    if article.bookmarked_at is not None:
        frontmatter["bookmarked"] = local_date(article.bookmarked_at)
    frontmatter["category"] = article.folder_path
    return frontmatter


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

    frontmatter = build_frontmatter(article)
    endpoint_frontmatter, body = split_endpoint_frontmatter(markdown_body)
    if endpoint_frontmatter is not None:
        # Foam reads only the first block, so the endpoint's keys must join ours.
        frontmatter = merge_frontmatter(frontmatter, endpoint_frontmatter)
        body = body.lstrip("\r\n")

    # Foam would read the page's own hashtags in the body as tags of the note.
    body, _ = escape_hashtags(body)
    content = dump_frontmatter(frontmatter) + body
    dest = dest_dir / filename
    # Path.write_text() would turn "\n" into "\r\n" on Windows, and so a CRLF in
    # the endpoint's Markdown into "\r\r\n".  Write the text as it is on every OS.
    write_markdown(dest, content)
    return dest
