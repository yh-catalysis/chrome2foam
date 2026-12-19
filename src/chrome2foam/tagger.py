"""Tag saved articles with an OpenAI-compatible Chat Completions API."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from chrome2foam.frontmatter import (
    dump_frontmatter,
    read_markdown,
    split_endpoint_frontmatter,
    split_frontmatter,
    write_markdown,
)

DEFAULT_PROMPT = """\
You add tags to an article for a personal knowledge base.
Reply with a JSON array of 3 to 5 tags and nothing else, for example ["python", "testing"].
Each tag names a topic of the article, in a word or a short phrase.
Write the tags in the language of the article.
Use hyphens instead of spaces, and do not start a tag with "#".
"""

_MAX_TAGS = 10
_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)


class TagError(Exception):
    """The API failed, or its reply held no tags."""


class TemporaryTagError(TagError):
    """A failure worth retrying: a timeout, 429, a 5xx status or an unreadable reply."""


@dataclass
class TaggerConfig:
    base_url: str
    model: str
    api_key: str | None = None
    reasoning_effort: str | None = None
    prompt: str = DEFAULT_PROMPT
    max_chars: int = 2000
    retries: int = 2
    timeout: float = 120.0


@dataclass
class Target:
    """A saved file to tag."""

    path: Path
    frontmatter: dict[str, Any]
    body: str


def has_tags(frontmatter: dict[str, Any]) -> bool:
    """Return whether the front matter has a non-empty ``tags``."""
    tags = frontmatter.get("tags")
    return isinstance(tags, (list, str)) and bool(tags)


def read_target(path: Path) -> Target | None | str:
    """Read *path*: a Target, None without front matter, or a reason to skip it."""
    frontmatter, rest = split_frontmatter(read_markdown(path))
    if frontmatter is None:
        return None
    body = rest.lstrip("\r\n")
    second, _ = split_endpoint_frontmatter(body)
    if second is not None:
        return "has a second front matter block; run `chrome2foam migrate` first"
    return Target(path, frontmatter, body)


def build_messages(target: Target, config: TaggerConfig) -> list[dict[str, str]]:
    """Send the title, category, description and the start of the body, not the whole body."""
    fm = target.frontmatter
    lines = []
    for label, key in (
        ("Title", "title"),
        ("Page title", "page_title"),
        ("Category", "category"),
        ("Description", "description"),
    ):
        value = fm.get(key)
        if isinstance(value, str) and value.strip():
            lines.append(f"{label}: {value.strip()}")
    excerpt = target.body.strip()[: config.max_chars]
    content = "\n".join(lines) + "\n\n" + excerpt
    return [
        {"role": "system", "content": config.prompt},
        {"role": "user", "content": content.strip()},
    ]


def parse_tags(reply: str) -> list[str]:
    """Read the JSON array of tags in *reply*, and tidy the tags for Foam."""
    reply = _THINK_BLOCK.sub("", reply)
    start, end = reply.find("["), reply.rfind("]")
    if start < 0 or end < start:
        raise TemporaryTagError(f"no JSON array in the reply: {_short(reply)}")
    try:
        values = json.loads(reply[start : end + 1])
    except ValueError as exc:
        raise TemporaryTagError(f"the JSON array does not parse: {_short(reply)}") from exc
    tags: list[str] = []
    for value in values if isinstance(values, list) else []:
        if not isinstance(value, str):
            continue
        tag = "-".join(value.strip().lstrip("#").split())
        if tag and tag not in tags:
            tags.append(tag)
    if not tags:
        raise TemporaryTagError(f"no tags in the reply: {_short(reply)}")
    return tags[:_MAX_TAGS]


def _short(text: str, limit: int = 200) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "..."


def request_tags(client: httpx.Client, target: Target, config: TaggerConfig) -> list[str]:
    """Ask the API once for tags."""
    payload: dict[str, Any] = {
        "model": config.model,
        "messages": build_messages(target, config),
    }
    # Not every API accepts reasoning_effort, so it is sent only when set.
    if config.reasoning_effort:
        payload["reasoning_effort"] = config.reasoning_effort
    headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
    url = config.base_url.rstrip("/") + "/chat/completions"
    try:
        resp = client.post(url, json=payload, headers=headers, timeout=config.timeout)
    except httpx.TransportError as exc:
        raise TemporaryTagError(f"{type(exc).__name__}: {exc}") from exc
    if not resp.is_success:
        message = f"HTTP {resp.status_code} {resp.reason_phrase}: {_short(resp.text)}"
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TemporaryTagError(message)
        raise TagError(message)
    try:
        content = resp.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise TemporaryTagError(f"unexpected response: {_short(resp.text)}") from exc
    if not isinstance(content, str):
        raise TemporaryTagError(f"unexpected response: {_short(resp.text)}")
    return parse_tags(content)


def tag_with_retries(client: httpx.Client, target: Target, config: TaggerConfig) -> list[str]:
    """Ask for tags, retrying temporary failures with a growing wait."""
    for attempt in range(config.retries + 1):
        try:
            return request_tags(client, target, config)
        except TemporaryTagError:
            if attempt == config.retries:
                raise
            time.sleep(2**attempt)
    raise AssertionError("unreachable")


def write_tags(target: Target, tags: list[str]) -> None:
    """Write *tags* into the first front matter block of the file."""
    frontmatter = dict(target.frontmatter)
    frontmatter["tags"] = tags
    write_markdown(target.path, dump_frontmatter(frontmatter) + target.body)
