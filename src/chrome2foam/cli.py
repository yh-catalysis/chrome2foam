"""CLI commands powered by Typer."""

from __future__ import annotations

import configparser
import os
import re
import time
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ThreadPoolExecutor,
    as_completed,
    wait,
)
from dataclasses import dataclass
from datetime import date, datetime, timezone
from datetime import time as dt_time
from pathlib import Path
from typing import Any

import httpx
import typer
from dotenv import load_dotenv
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from chrome2foam.config import default_chrome_bookmarks_path
from chrome2foam.database import get_session, init_db
from chrome2foam.extractor import parse_bookmarks
from chrome2foam.fetcher import (
    FetchError,
    FetchResult,
    fetch_markdown,
    local_date,
    save_markdown,
)
from chrome2foam.filter_config import (
    SelectorRule,
    ensure_config,
    ensure_example,
    load_rules,
    load_selectors,
    selector_for,
    should_keep,
)
from chrome2foam.frontmatter import read_markdown, split_endpoint_frontmatter, write_markdown
from chrome2foam.migrate import UnreadableFrontmatterError, migrate_text
from chrome2foam.models import Article
from chrome2foam.scheduler import DomainScheduler, domain_of
from chrome2foam.tagger import (
    TagError,
    TaggerConfig,
    Target,
    has_tags,
    read_target,
    tag_with_retries,
    write_tags,
)

app = typer.Typer(help="chrome2foam - Sync Chrome bookmarks to Markdown inbox.")

_ENV_EXAMPLE_TEXT = """\
# chrome2foam environment variables
# ===================================
# Copy this file to .env and fill in your values.
# .env contains secrets and must NOT be committed to version control.

# Cloudflare Workers endpoint for the Web2Markdown API.
# Example: https://web2markdown-worker.<your-subdomain>.workers.dev/api/fetch
CHROME2FOAM_ENDPOINT=

# Bearer token set via: npx wrangler secret put AUTH_TOKEN
CHROME2FOAM_SECRET=

# OpenAI-compatible Chat Completions API for the `tag` command.
# Local LLM examples: http://localhost:11434/v1 (Ollama), http://localhost:1234/v1 (LM Studio)
CHROME2FOAM_TAG_BASE_URL=
# A model your API offers. There is no default: list them with `curl <base-url>/models`.
CHROME2FOAM_TAG_MODEL=
# Leave empty for a local LLM that needs no key.
CHROME2FOAM_TAG_API_KEY=
# Optional, e.g. "none" or "low" to turn down a reasoning model. Not sent when empty.
CHROME2FOAM_TAG_REASONING_EFFORT=
"""


def _ensure_env_example(path: Path = Path(".env.example")) -> bool:
    """Write .env.example from built-in template if it does not exist yet.

    Returns True when a new file was created.
    """
    if path.exists():
        return False
    path.write_text(_ENV_EXAMPLE_TEXT, encoding="utf-8")
    return True


def _ensure_env_in_gitignore() -> bool:
    """Create a minimal .gitignore containing .env if no .gitignore exists in cwd.

    Never modifies an existing .gitignore.
    Returns True when a new file was created.
    """
    gitignore = Path(".gitignore")
    if gitignore.exists():
        return False
    gitignore.write_text(".env\n*.db", encoding="utf-8")
    return True


_SOURCE_LINE = re.compile(r'^source:\s*"([^"]+)"', re.MULTILINE)


def _saved_frontmatter(text: str) -> dict[str, Any] | None:
    """Return the front matter of a saved Markdown file if it has a ``source``, or None."""
    frontmatter, _ = split_endpoint_frontmatter(text)
    if frontmatter is None:
        # Files saved before the front matter was written as YAML may not parse,
        # e.g. when the title contains a double quote.
        m = _SOURCE_LINE.search(text)
        return {"source": m.group(1)} if m else None
    if not isinstance(frontmatter.get("source"), str):
        return None
    return frontmatter


def _text_value(frontmatter: dict[str, Any], key: str) -> str:
    value = frontmatter.get(key)
    return value if isinstance(value, str) else ""


def _bookmarked_at(value: object) -> datetime | None:
    """Turn the ``bookmarked`` day back into a naive UTC time that falls on that local day."""
    if isinstance(value, str):
        try:
            value = date.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime):
        value = value.date()
    if not isinstance(value, date):
        return None
    # Noon rather than midnight, so that a DST change cannot move it to another day.
    local_noon = datetime.combine(value, dt_time(12)).astimezone()
    return local_noon.astimezone(timezone.utc).replace(tzinfo=None)


def _article_from_file(frontmatter: dict[str, Any], removed_at: datetime) -> Article:
    return Article(
        url=frontmatter["source"],
        title=_text_value(frontmatter, "title"),
        folder_path=_text_value(frontmatter, "category"),
        bookmarked_at=_bookmarked_at(frontmatter.get("bookmarked")),
        status="FETCHED",
        removed_at=removed_at,
    )


@dataclass
class _Recovery:
    recovered: int = 0
    recreated: int = 0


def _recover_from_inbox(engine, inbox: Path, now: datetime) -> _Recovery:
    """Mark DB articles whose Markdown file is in *inbox* as FETCHED.

    A file whose URL has no row gets one, made from its front matter.  Every
    bookmark in Chrome has a row by now, so such a URL is no longer in Chrome.
    """
    result = _Recovery()
    with get_session(engine) as session:
        for md_file in sorted(inbox.rglob("*.md")):
            try:
                text = md_file.read_text(encoding="utf-8")
            except OSError:
                continue
            frontmatter = _saved_frontmatter(text)
            if frontmatter is None:
                continue
            article = session.get(Article, frontmatter["source"])
            if article is None:
                session.add(_article_from_file(frontmatter, now))
                result.recreated += 1
            elif article.status != "FETCHED":
                article.status = "FETCHED"
                result.recovered += 1
        session.commit()
    return result


def _remove_missing(session, current_urls: set[str], now: datetime) -> tuple[int, int]:
    """Delete the rows Chrome no longer has, except FETCHED ones, which are kept.

    Returns (deleted, kept).  Inbox Markdown files are intentionally left on disk.
    """
    db_urls = {url for (url,) in session.query(Article.url).all()}
    removed_urls = db_urls - current_urls
    if not removed_urls:
        return 0, 0
    missing = Article.url.in_(removed_urls)
    deleted = (
        session.query(Article)
        .filter(missing, Article.status != "FETCHED")
        .delete(synchronize_session=False)
    )
    kept = session.query(Article).filter(missing, Article.status == "FETCHED").count()
    session.query(Article).filter(
        missing, Article.status == "FETCHED", Article.removed_at.is_(None)
    ).update({Article.removed_at: now}, synchronize_session=False)
    return deleted, kept


@app.command()
def sync(
    bookmarks: Path | None = typer.Option(
        None,
        "--bookmarks",
        "-b",
        help="Path to Chrome Bookmarks JSON. Auto-detected if omitted.",
    ),
    db: Path = typer.Option(
        "chrome2foam.db",
        "--db",
        help="Path to the SQLite database file.",
    ),
    inbox: Path = typer.Option(
        "./inbox",
        "--inbox",
        "-i",
        help="Inbox directory to scan for already-fetched Markdown files.",
    ),
) -> None:
    """Import Chrome bookmarks into the local SQLite database (UPSERT).

    Also scans the inbox directory and marks articles whose Markdown file
    already exists as FETCHED, recovering from interrupted fetch runs.
    """
    if bookmarks is None:
        bookmarks = default_chrome_bookmarks_path()

    if not bookmarks.exists():
        typer.echo(f"Bookmarks file not found: {bookmarks}", err=True)
        raise typer.Exit(code=1)

    engine = init_db(db)
    rows = list(parse_bookmarks(bookmarks))
    current_urls = {row["url"] for row in rows}
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    with get_session(engine) as session:
        for row in rows:
            stmt = (
                sqlite_insert(Article)
                .values(
                    url=row["url"],
                    title=row["title"],
                    folder_path=row["folder_path"],
                    bookmarked_at=row["bookmarked_at"],
                    status="PENDING",
                )
                .on_conflict_do_update(
                    index_elements=["url"],
                    set_={
                        "title": row["title"],
                        "folder_path": row["folder_path"],
                        "bookmarked_at": row["bookmarked_at"],
                        "removed_at": None,
                        # status and added_at are preserved as-is
                    },
                )
            )
            session.execute(stmt)
        deleted, kept = _remove_missing(session, current_urls, now)
        session.commit()

    typer.echo(f"Processed {len(rows)} bookmarks ({deleted} removed from DB, {kept} fetched kept).")

    if inbox.is_dir():
        recovery = _recover_from_inbox(engine, inbox, now)
        if recovery.recovered:
            typer.echo(f"Recovered {recovery.recovered} articles from {inbox}.")
        if recovery.recreated:
            typer.echo(f"Recreated {recovery.recreated} rows from files in {inbox}.")

    if ensure_example():
        typer.echo("Created filter.ini.example  (copy to filter.ini and customize rules)")
    if _ensure_env_example():
        typer.echo("Created .env.example  (copy to .env and fill in your credentials)")
    if _ensure_env_in_gitignore():
        typer.echo("Created .gitignore with .env and *.db (add other secrets manually if needed)")


def _evaluate_article(
    article: Article,
    rules: list,
    dry_run: bool,
    verbose: bool,
) -> tuple[int, int, int, int]:
    """Apply filter rules to one article.

    Returns (pending_kept, pending_ignored, error_reset, error_ignored).
    """
    keep, reason = should_keep(article.url, article.folder_path, rules)
    if verbose:
        tag = "KEEP  " if keep else "IGNORE"
        typer.echo(f"{tag}  [{reason}]  ({article.status})")
        typer.echo(f"        url:    {article.url}")
        typer.echo(f"        folder: {article.folder_path}")
    orig_status = article.status
    if keep:
        if orig_status == "ERROR":
            if not dry_run:
                article.status = "PENDING"
            return 0, 0, 1, 0
        return 1, 0, 0, 0
    if not dry_run:
        article.status = "IGNORED"
    if orig_status == "ERROR":
        return 0, 0, 0, 1
    return 0, 1, 0, 0


@app.command(name="filter")
def filter_cmd(
    db: Path = typer.Option("chrome2foam.db", "--db", help="SQLite database path."),
    config: Path = typer.Option(
        "filter.ini",
        "--config",
        "-c",
        help="Filter rules INI file (created with defaults if absent).",
    ),
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Print rule match details for every bookmark."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", "-n", help="Show what would happen without writing to DB."
    ),
    retry_gone: bool = typer.Option(
        False, "--retry-gone", help="Turn GONE bookmarks back into ERROR before evaluating."
    ),
) -> None:
    """Apply filter rules to PENDING and ERROR bookmarks.

    PENDING bookmarks that do not match any keep-rule are marked IGNORED.
    ERROR bookmarks are re-evaluated: matching a keep-rule resets them to
    PENDING (so they will be retried on the next fetch); otherwise they are
    marked IGNORED.  After this command, no ERROR rows should remain.
    GONE bookmarks (the page answered 404 or 410) are left as they are,
    unless --retry-gone turns them into ERROR first.
    """
    if ensure_config(config):
        typer.echo(f"Created filter config: {config}  (copied from filter.ini.example)")
        typer.echo("Edit it to customize the rules, then run this command again.")

    try:
        rules = load_rules(config)
    except ValueError as exc:
        typer.echo(f"Config error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    engine = init_db(db)
    with get_session(engine) as session:
        gone_retried = 0
        if retry_gone:
            # Not committed on --dry-run: the session rolls back when it closes.
            gone_retried = (
                session.query(Article)
                .filter(Article.status == "GONE")
                .update({Article.status: "ERROR"}, synchronize_session=False)
            )
        total = session.query(Article).count()
        old_pending = session.query(Article).filter(Article.status == "PENDING").count()
        old_ignored = session.query(Article).filter(Article.status == "IGNORED").count()
        old_error = session.query(Article).filter(Article.status == "ERROR").count()
        targets = session.query(Article).filter(Article.status.in_(["PENDING", "ERROR"])).all()
        pending_kept = 0
        pending_ignored = 0
        error_reset = 0
        error_ignored = 0
        for article in targets:
            pk, pi, er, ei = _evaluate_article(article, rules, dry_run, verbose)
            pending_kept += pk
            pending_ignored += pi
            error_reset += er
            error_ignored += ei
        if not dry_run:
            session.commit()

    new_pending = pending_kept + error_reset
    new_ignored = old_ignored + pending_ignored + error_ignored
    nc_pending = "  (no change)" if new_pending == old_pending else ""
    nc_ignored = "  (no change)" if new_ignored == old_ignored else ""
    typer.echo(f"Total:   {total:>6,}")
    if retry_gone:
        typer.echo(f"GONE:    {gone_retried:>6,} -> ERROR")
    typer.echo(f"PENDING: {old_pending:>6,} -> {new_pending:>6,}{nc_pending}")
    typer.echo(f"IGNORED: {old_ignored:>6,} -> {new_ignored:>6,}{nc_ignored}")
    if old_error:
        typer.echo(
            f"ERROR:   {old_error:>6,} -> PENDING: {error_reset:,}, IGNORED: {error_ignored:,}"
        )
    if dry_run:
        typer.echo("(dry-run: no changes written)")


@dataclass
class _FetchCounts:
    ok: int = 0
    err: int = 0
    gone: int = 0
    untagged: int = 0
    whole_page: int = 0
    partial: int = 0


def _save_result(
    article: Article, future: Future[FetchResult], output: Path, counts: _FetchCounts
) -> None:
    """Save one fetched article, or mark it ERROR or GONE, and count the outcome."""
    try:
        result = future.result()
        save_markdown(article, result.markdown, output)
    except FetchError as exc:
        if exc.gone:
            typer.echo(f"GONE fetching {article.url}: {exc}", err=True)
            article.status = "GONE"
            counts.gone += 1
        else:
            typer.echo(f"ERROR fetching {article.url}: {exc}", err=True)
            article.status = "ERROR"
            counts.err += 1
        return
    except Exception as exc:  # noqa: BLE001
        typer.echo(f"ERROR fetching {article.url}: {exc}", err=True)
        article.status = "ERROR"
        counts.err += 1
        return
    article.status = "FETCHED"
    counts.ok += 1
    if result.tag_status not in (None, "ok"):
        _warn_untagged(article.url, result.tag_status, result.tag_error)
        counts.untagged += 1
    if result.whole_page:
        typer.echo(f"WHOLE PAGE saved {article.url}", err=True)
        counts.whole_page += 1
    if result.partial_reason:
        typer.echo(f"PARTIAL saved {article.url}: {result.partial_reason}", err=True)
        counts.partial += 1


def _warn_untagged(url: str, status: str, error: str | None) -> None:
    """Report an article the endpoint saved without tags."""
    detail = f"{status}: {error}" if error else status
    typer.echo(f"WARNING saved without tags {url}: {detail}", err=True)


def _selector_rules(config: Path) -> list[SelectorRule]:
    """Load the CSS selectors in *config*, or exit when the file cannot be read as rules."""
    try:
        return load_selectors(config)
    except (ValueError, configparser.Error) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command()
def fetch(
    db: Path = typer.Option("chrome2foam.db", "--db", help="SQLite database path."),
    endpoint: str | None = typer.Option(
        None,
        "--endpoint",
        "-e",
        help="Cloudflare Workers endpoint URL. Overrides CHROME2FOAM_ENDPOINT in .env.",
    ),
    secret: str | None = typer.Option(
        None,
        "--secret",
        "-s",
        help="Bearer token for authentication. Overrides CHROME2FOAM_SECRET in .env.",
    ),
    output: Path = typer.Option(
        "./inbox",
        "--output",
        "-o",
        help="Directory for saved Markdown files.",
    ),
    concurrency: int = typer.Option(
        4,
        "--concurrency",
        "-c",
        min=1,
        help="Articles fetched at a time, each from a different domain.",
    ),
    interval: float = typer.Option(
        3.0,
        "--interval",
        min=0.0,
        help="Seconds to wait after a response before the next request to the same domain.",
    ),
    main_content: bool = typer.Option(
        True,
        "--main-content/--no-main-content",
        help="Ask the endpoint to convert only the main content of the page.",
    ),
    multi_page: bool | None = typer.Option(
        None,
        "--multi-page/--no-multi-page",
        help="Ask the endpoint to join the pages of an article split into several."
        " On by default, except with --no-main-content.",
        show_default=False,
    ),
    config: Path = typer.Option(
        "filter.ini",
        "--config",
        help="INI file whose [css_selectors] name the main content of sites.",
    ),
) -> None:
    """Fetch Markdown for PENDING articles via Cloudflare Workers and save.

    Articles from different domains are fetched in parallel.  Requests to one
    domain are never sent at the same time, and wait --interval seconds after the
    previous response.  Each result is committed to the DB as it arrives.
    """
    load_dotenv(dotenv_path=Path(".env"))

    resolved_endpoint = endpoint or os.getenv("CHROME2FOAM_ENDPOINT")
    resolved_secret = secret or os.getenv("CHROME2FOAM_SECRET")

    if not resolved_endpoint:
        typer.echo(
            "Error: endpoint is required. Set CHROME2FOAM_ENDPOINT in .env or use --endpoint.",
            err=True,
        )
        raise typer.Exit(code=1)

    # --no-main-content saves whole pages, so the selectors do not apply either.
    selectors = _selector_rules(config) if main_content else []
    # Endpoints that reject unknown keys need --no-main-content alone to send only the URL.
    join_pages = main_content if multi_page is None else multi_page

    engine = init_db(db)

    with get_session(engine) as session:
        pending = session.query(Article).filter(Article.status == "PENDING").all()
        scheduler = DomainScheduler([(domain_of(a.url), a) for a in pending], interval)
        counts = _FetchCounts()

        def fetch_one(url: str) -> FetchResult:
            return fetch_markdown(
                url,
                resolved_endpoint,
                resolved_secret,
                main_content=main_content,
                css_selector=selector_for(url, selectors),
                multi_page=join_pages,
            )

        pool = ThreadPoolExecutor(max_workers=concurrency)
        running: dict[Future[FetchResult], tuple[str, Article]] = {}
        try:
            while scheduler or running:
                now = time.monotonic()
                while len(running) < concurrency and (picked := scheduler.pop(now)):
                    domain, article = picked
                    # Read the URL here: the session must stay in this thread.
                    running[pool.submit(fetch_one, article.url)] = (domain, article)
                wait_for = scheduler.wait_time(now) if len(running) < concurrency else None
                if not running:
                    time.sleep(wait_for or 0)
                    continue
                finished, _ = wait(running, timeout=wait_for, return_when=FIRST_COMPLETED)
                for future in finished:
                    domain, article = running.pop(future)
                    scheduler.done(domain, time.monotonic())
                    _save_result(article, future, output, counts)
                    session.commit()  # persist each result immediately; safe on Ctrl+C
        finally:
            # On Ctrl+C, drop the requests not sent yet; articles in flight stay PENDING.
            pool.shutdown(wait=False, cancel_futures=True)

    ok, err, untagged = counts.ok, counts.err, counts.untagged
    gone = f", gone {counts.gone}" if counts.gone else ""
    without_tags = f", without tags {untagged}" if untagged else ""
    whole_page = f", whole page {counts.whole_page}" if counts.whole_page else ""
    partial = f", partial {counts.partial}" if counts.partial else ""
    typer.echo(f"Fetched {ok}, errors {err}{gone}{without_tags}{whole_page}{partial}.")


@app.command()
def folders(
    db: Path = typer.Option("chrome2foam.db", "--db", help="SQLite database path."),
    status: str = typer.Option(
        "ALL",
        "--status",
        "-s",
        help="Filter by status: PENDING, IGNORED, FETCHED, ERROR, GONE, ALL.",
    ),
) -> None:
    """List unique folder paths recorded in the database."""
    engine = init_db(db)
    with get_session(engine) as session:
        q = session.query(Article)
        if status.upper() != "ALL":
            q = q.filter(Article.status == status.upper())
        fps = sorted({a.folder_path for a in q.all()})
    for fp in fps:
        typer.echo(fp)


@app.command()
def errors(
    db: Path = typer.Option("chrome2foam.db", "--db", help="SQLite database path."),
    gone: bool = typer.Option(
        False, "--gone", help="List GONE articles (the page answered 404 or 410) instead."
    ),
) -> None:
    """List all articles with ERROR status, sorted by folder path."""
    status = "GONE" if gone else "ERROR"
    engine = init_db(db)
    with get_session(engine) as session:
        rows = (
            session.query(Article)
            .filter(Article.status == status)
            .order_by(Article.folder_path, Article.url)
            .all()
        )
    if not rows:
        typer.echo(f"No {status} articles.")
        return
    for a in rows:
        typer.echo(f"{a.folder_path}\t{a.url}")


@app.command()
def migrate(
    inbox: Path = typer.Option(
        "./inbox", "--inbox", "-i", help="Inbox directory with saved Markdown files."
    ),
    db: Path = typer.Option("chrome2foam.db", "--db", help="SQLite database path."),
    dry_run: bool = typer.Option(
        False, "--dry-run", "-n", help="Show what would change without writing files."
    ),
) -> None:
    """Bring saved Markdown files up to date.

    Merges a second front matter block left by older versions into the first one,
    adds `bookmarked` from the DB (run `sync` first), and escapes hashtags in the
    body that Foam would read as tags.  Files that are already
    up to date, and files without front matter, are left as they are.
    """
    if not inbox.is_dir():
        typer.echo(f"Inbox directory not found: {inbox}", err=True)
        raise typer.Exit(code=1)

    engine = init_db(db)
    with get_session(engine) as session:
        bookmarked = {
            a.url: local_date(a.bookmarked_at)
            for a in session.query(Article).filter(Article.bookmarked_at.is_not(None))
        }

    updated = 0
    unchanged = 0
    unreadable = 0
    for md_file in sorted(inbox.rglob("*.md")):
        text = read_markdown(md_file)
        try:
            result = migrate_text(text, bookmarked)
        except UnreadableFrontmatterError:
            typer.echo(f"SKIP {md_file}: the front matter is not valid YAML", err=True)
            unreadable += 1
            continue
        if not result.changes:
            unchanged += 1
            continue
        typer.echo(f"{md_file}: {'; '.join(result.changes)}")
        if not dry_run:
            write_markdown(md_file, result.text)
        updated += 1

    verb = "Would update" if dry_run else "Updated"
    typer.echo(f"{verb} {updated} files ({unchanged} unchanged, {unreadable} skipped).")
    if dry_run:
        typer.echo("(dry-run: no files written)")


def _tag_config(
    base_url: str | None,
    model: str | None,
    api_key: str | None,
    reasoning_effort: str | None,
    prompt_file: Path | None,
) -> TaggerConfig:
    """Resolve the tag options from arguments and .env, or exit with what is missing."""
    load_dotenv(dotenv_path=Path(".env"))
    base_url = base_url or os.getenv("CHROME2FOAM_TAG_BASE_URL")
    model = model or os.getenv("CHROME2FOAM_TAG_MODEL")
    if not base_url:
        typer.echo(
            "Error: the API base URL is required. Set CHROME2FOAM_TAG_BASE_URL in .env"
            " or use --base-url, e.g. http://localhost:11434/v1 for Ollama.",
            err=True,
        )
        raise typer.Exit(code=1)
    if not model:
        typer.echo(
            "Error: the model is required and has no default, because the models on offer"
            " differ by API. Set CHROME2FOAM_TAG_MODEL in .env or use --model."
            f" To list the models: curl {base_url.rstrip('/')}/models",
            err=True,
        )
        raise typer.Exit(code=1)
    config = TaggerConfig(
        base_url=base_url,
        model=model,
        api_key=api_key or os.getenv("CHROME2FOAM_TAG_API_KEY") or None,
        reasoning_effort=reasoning_effort or os.getenv("CHROME2FOAM_TAG_REASONING_EFFORT") or None,
    )
    if prompt_file is not None:
        config.prompt = prompt_file.read_text(encoding="utf-8")
    return config


def _tag_targets(inbox: Path, force: bool, limit: int | None) -> tuple[list[Target], int, int]:
    """Return (files to tag, files skipped as already tagged, files skipped for a reason)."""
    targets: list[Target] = []
    tagged = 0
    skipped = 0
    for md_file in sorted(inbox.rglob("*.md")):
        target = read_target(md_file)
        if target is None:
            continue
        if isinstance(target, str):
            typer.echo(f"SKIP {md_file}: {target}", err=True)
            skipped += 1
        elif has_tags(target.frontmatter) and not force:
            tagged += 1
        elif limit is None or len(targets) < limit:
            targets.append(target)
    return targets, tagged, skipped


@app.command()
def tag(
    inbox: Path = typer.Option(
        "./inbox", "--inbox", "-i", help="Inbox directory with saved Markdown files."
    ),
    base_url: str | None = typer.Option(
        None,
        "--base-url",
        help="OpenAI-compatible API base URL. Overrides CHROME2FOAM_TAG_BASE_URL in .env.",
    ),
    model: str | None = typer.Option(
        None, "--model", "-m", help="Model name. Overrides CHROME2FOAM_TAG_MODEL in .env."
    ),
    api_key: str | None = typer.Option(
        None, "--api-key", help="API key. Overrides CHROME2FOAM_TAG_API_KEY in .env."
    ),
    reasoning_effort: str | None = typer.Option(
        None,
        "--reasoning-effort",
        help="Sent as reasoning_effort only when set. Overrides"
        " CHROME2FOAM_TAG_REASONING_EFFORT in .env.",
    ),
    prompt_file: Path | None = typer.Option(
        None, "--prompt-file", help="File with the system prompt to use instead of the default."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", "-n", help="Ask for tags and show them without writing files."
    ),
    force: bool = typer.Option(False, "--force", help="Tag articles that already have tags."),
    concurrency: int = typer.Option(1, "--concurrency", "-c", min=1, help="Requests at a time."),
    retries: int = typer.Option(
        2, "--retries", min=0, help="Retries for timeouts, 429, 5xx and unreadable replies."
    ),
    max_chars: int = typer.Option(
        2000, "--max-chars", min=0, help="Characters from the start of the body to send."
    ),
    limit: int | None = typer.Option(
        None, "--limit", min=1, help="Tag at most this many articles."
    ),
) -> None:
    """Add tags to saved articles that have none, with an OpenAI-compatible API.

    Sends the title, category, description and the start of the body, never the
    whole body.  Each file is written as soon as its tags arrive, so after an
    interruption, running the command again goes on with the rest.
    """
    if not inbox.is_dir():
        typer.echo(f"Inbox directory not found: {inbox}", err=True)
        raise typer.Exit(code=1)
    config = _tag_config(base_url, model, api_key, reasoning_effort, prompt_file)
    config.retries = retries
    config.max_chars = max_chars

    targets, already, skipped = _tag_targets(inbox, force, limit)
    done = 0
    errors = 0
    with httpx.Client() as client, ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = {pool.submit(tag_with_retries, client, t, config): t for t in targets}
        try:
            for future in as_completed(futures):
                target = futures[future]
                try:
                    tags = future.result()
                except TagError as exc:
                    typer.echo(f"ERROR {target.path}: {exc}", err=True)
                    errors += 1
                    continue
                if not dry_run:
                    write_tags(target, tags)
                typer.echo(f"{target.path}: {', '.join(tags)}")
                done += 1
        except KeyboardInterrupt:
            for future in futures:
                future.cancel()
            raise

    verb = "Would tag" if dry_run else "Tagged"
    typer.echo(f"{verb} {done}, errors {errors} ({already} already tagged, {skipped} skipped).")
    if dry_run:
        typer.echo("(dry-run: no files written)")
