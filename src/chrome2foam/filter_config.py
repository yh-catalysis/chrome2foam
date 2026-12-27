"""Filter rule configuration loaded from an INI file."""

from __future__ import annotations

import configparser
import re
from pathlib import Path

# --------------------------------------------------------------------------- #
#  Evaluation order                                                             #
# --------------------------------------------------------------------------- #

VALID_ORDER_TOKENS = frozenset(
    {"url_include", "url_exclude", "folder_include", "folder_exclude"},
)
DEFAULT_ORDER = ["url_include", "url_exclude", "folder_include", "folder_exclude"]

# --------------------------------------------------------------------------- #
#  Default config written on first run                                         #
# --------------------------------------------------------------------------- #

DEFAULT_CONFIG_TEXT = """\
# chrome2foam filter configuration
# ==================================
# Patterns are Python regexes matched case-insensitively.
# Copy filter.ini.example to filter.ini and customize it to your needs.
#
# Each bookmark is evaluated against four rule sections in order:
#   url_include    -> always keep  (matched against URL)
#   url_exclude    -> ignore       (matched against URL)
#   folder_include -> always keep  (matched against folder path, e.g. "Bar/Tech")
#   folder_exclude -> ignore       (matched against folder path)
#
# The first matching rule wins.  If nothing matches, the bookmark is kept.
# Override the order in [settings] evaluation_order.
#
# Syntax tips:
#   - One pattern per line; lines starting with # are comments
#   - .  = any single character,   .* = any sequence
#   - ^  = start,  $ = end
#   - Use \\. to match a literal dot  (e.g. medium\\.com)

# ============================================================
# [settings]  Optional global options
# ============================================================
[settings]
# Customize evaluation order (comma-separated, any subset is valid):
# evaluation_order = url_include, url_exclude, folder_include, folder_exclude

# ============================================================
# [url_include]  Always keep URLs matching these patterns.
# Checked before url_exclude -- use this to rescue specific URLs.
# ============================================================
[url_include]
patterns =
    # (remove the leading # to activate a pattern)
    # medium\\.com/
    # dev\\.to/
    # substack\\.com/p/
    # hashnode\\.dev/

# ============================================================
# [url_exclude]  Ignore URLs matching these patterns.
# ============================================================
[url_exclude]
patterns =
    # Chrome internal pages and extensions
    ^chrome:
    ^chrome-extension:

    # Top-level pages with no meaningful path
    ^https?://[^/]+/?$

    # Login / sign-up pages
    /login
    /signin
    /signup
    /register
    /account

    # Social media / video (uncomment to enable)
    # twitter\\.com
    # x\\.com
    # youtube\\.com
    # instagram\\.com
    # facebook\\.com

    # Shopping / misc (uncomment to enable)
    # amazon\\.com

# ============================================================
# [folder_include]  Always keep bookmarks in matching folders.
# Matched against the folder path, e.g. "Bookmarks Bar/Tech/Python".
# ============================================================
[folder_include]
patterns =
    # (remove the leading # to activate a pattern)
    # ^Bookmarks Bar/Reading

# ============================================================
# [folder_exclude]  Ignore bookmarks in matching folders.
# ============================================================
[folder_exclude]
patterns =
    # (remove the leading # to activate a pattern)
    # /Shopping
    # /Social

# ============================================================
# [css_selectors]  Main content of sites where `fetch` saves the whole page.
# One rule per line: a URL pattern, spaces, then a CSS selector.
# The first matching line wins, so put rules for specific paths first.
# Subdomains count only if the pattern matches them:
#   ^https?://example\\.com/           example.com only
#   ^https?://([^/]+\\.)?example\\.com/  example.com and its subdomains
# ============================================================
[css_selectors]
patterns =
    # (remove the leading # to activate a rule)
    # ^https?://example\\.com/blog/  .post-body
    # ^https?://example\\.com/       #article-body
"""


# --------------------------------------------------------------------------- #
#  Public API                                                                  #
# --------------------------------------------------------------------------- #


def ensure_example(path: Path = Path("filter.ini.example")) -> bool:
    """Write *path* from the built-in DEFAULT_CONFIG_TEXT if it does not exist yet.

    Called by ``sync`` so users always have a template to copy from.
    Returns True when a new file was created.
    """
    if path.exists():
        return False
    path.write_text(DEFAULT_CONFIG_TEXT, encoding="utf-8")
    return True


def ensure_config(path: Path) -> bool:
    """Copy filter.ini.example (from cwd) to *path* if it does not exist yet.

    Falls back to the built-in DEFAULT_CONFIG_TEXT when the example file is
    not found in the current directory.

    Returns True when a new file was created.
    """
    if path.exists():
        return False
    example = Path("filter.ini.example")
    if example.exists():
        path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        path.write_text(DEFAULT_CONFIG_TEXT, encoding="utf-8")
    return True


# Rule = (field, action, compiled_patterns)
#   field  : "url" or "folder"
#   action : "include" or "exclude"
Rule = tuple[str, str, list[re.Pattern]]


def load_rules(path: Path) -> list[Rule]:
    """Parse *path* and return an ordered list of ``(field, action, patterns)``.

    Evaluation proceeds through the list; the first matching rule determines
    the outcome ("include" = keep, "exclude" = ignore).
    """
    cp = _read_config(path)

    # Resolve evaluation order
    order_raw = cp.get("settings", "evaluation_order", fallback="").strip()
    if order_raw:
        order = [t.strip() for t in order_raw.split(",") if t.strip()]
        invalid = [t for t in order if t not in VALID_ORDER_TOKENS]
        if invalid:
            raise ValueError(
                f"Unknown evaluation_order token(s) in {path}: {invalid!r}."
                f" Valid tokens: {sorted(VALID_ORDER_TOKENS)}",
            )
    else:
        order = DEFAULT_ORDER

    # Compile all sections upfront
    section_patterns: dict[str, list[re.Pattern]] = {
        token: _compile(cp.get(token, "patterns", fallback=""), path)
        for token in VALID_ORDER_TOKENS
    }

    # Build ordered rule list, skipping empty sections
    rules: list[Rule] = []
    for token in order:
        field, action = token.split("_", 1)  # "url_include" -> ("url", "include")
        patterns = section_patterns[token]
        if patterns:
            rules.append((field, action, patterns))
    return rules


# (URL pattern, CSS selector)
SelectorRule = tuple[re.Pattern, str]


def load_selectors(path: Path) -> list[SelectorRule]:
    """Return the ``[css_selectors]`` rules in *path*, in order; empty if there are none.

    A URL pattern has no spaces, but a selector may (``#main .body``), so each
    line is split at the first run of spaces.
    """
    # raw: "%" in a pattern or selector is not configparser interpolation.
    text = _read_config(path).get("css_selectors", "patterns", fallback="", raw=True)
    rules: list[SelectorRule] = []
    for line in _rule_lines(text):
        pattern, *rest = line.split(maxsplit=1)
        if not rest:
            raise ValueError(f"{path}: no CSS selector after the URL pattern {pattern!r}")
        rules.append((_compile_one(pattern, path), rest[0]))
    return rules


def selector_for(url: str, rules: list[SelectorRule]) -> str | None:
    """Return the CSS selector of the first rule matching *url*, or None."""
    return next((selector for pattern, selector in rules if pattern.search(url)), None)


def should_keep(url: str, folder_path: str, rules: list[Rule]) -> tuple[bool, str]:
    """Return ``(keep, reason)`` for the bookmark.

    *keep* is True if the bookmark should remain PENDING.
    *reason* is a human-readable string identifying the matching rule,
    or ``"(no match: default keep)"`` when nothing matched.

    Rules are evaluated in order; the first match determines the outcome.
    """
    for field, action, patterns in rules:
        section = f"{'url' if field == 'url' else 'folder'}_{action}"
        target = url if field == "url" else folder_path
        for p in patterns:
            if p.search(target):
                return action == "include", f"{section}[{p.pattern}]"
    return True, "(no match: default keep)"


# --------------------------------------------------------------------------- #
#  Internal helpers                                                            #
# --------------------------------------------------------------------------- #


def _read_config(path: Path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(
        comment_prefixes=("#", ";"),
        inline_comment_prefixes=None,  # keep '#' inside multiline values as-is
    )
    cp.read(path, encoding="utf-8")
    return cp


def _rule_lines(raw: str) -> list[str]:
    lines = [line.strip() for line in raw.splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


def _compile_one(pattern: str, source: Path) -> re.Pattern:
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"{source}: invalid regex {pattern!r}: {exc}") from exc


def _compile(raw: str, source: Path) -> list[re.Pattern]:
    return [_compile_one(line, source) for line in _rule_lines(raw)]
