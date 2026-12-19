"""Check that tag adds tags only to saved articles that have none."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chrome2foam.cli import app
from chrome2foam.frontmatter import split_frontmatter
from chrome2foam.tagger import TemporaryTagError, parse_tags

UNTAGGED = "---\ntitle: Untagged\nsource: https://example.com/a\n---\n\n# A\n\n" + "x" * 5000
EMPTY_TAGS = "---\ntitle: Empty\nsource: https://example.com/b\ntags: []\n---\n\n# B\n"
TAGGED = "---\ntitle: Tagged\nsource: https://example.com/c\ntags:\n- kept\n---\n\n# C\n"
NO_FRONTMATTER = "# No front matter\n"
TWO_BLOCKS = (
    "---\ntitle: Two\nsource: https://example.com/d\n---\n\n---\ndescription: x\n---\n\n# D\n"
)


class _FakeChat(BaseHTTPRequestHandler):
    """Stand-in for an OpenAI-compatible Chat Completions API."""

    received: list[tuple[str, str | None, dict]] = []
    # Status codes to answer before answering normally.
    failures: list[int] = []
    reply = '<think>Let me see.</think>```json\n["Python", "#unit test", "python", "Python"]\n```'

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        self.received.append(
            (self.path, self.headers["Authorization"], json.loads(self.rfile.read(length)))
        )
        if self.failures:
            self.send_response(self.failures.pop(0))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps({"choices": [{"message": {"content": self.reply}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Keep the test output clean."""


@pytest.fixture
def api_url() -> Iterator[str]:
    _FakeChat.received.clear()
    _FakeChat.failures.clear()
    server = HTTPServer(("127.0.0.1", 0), _FakeChat)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def inbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)  # no .env here
    for name in [n for n in os.environ if n.startswith("CHROME2FOAM_TAG_")]:
        monkeypatch.delenv(name)
    folder = tmp_path / "inbox" / "Bar"
    folder.mkdir(parents=True)
    for name, text in [
        ("untagged.md", UNTAGGED),
        ("empty.md", EMPTY_TAGS),
        ("tagged.md", TAGGED),
        ("plain.md", NO_FRONTMATTER),
        ("two.md", TWO_BLOCKS),
    ]:
        (folder / name).write_text(text, encoding="utf-8")
    return folder


def _tag(*args: str) -> tuple[int, str, str]:
    result = CliRunner().invoke(app, ["tag", *args])
    return result.exit_code, result.stdout, result.stderr


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_tags_only_untagged_articles(inbox: Path, api_url: str) -> None:
    code, out, err = _tag("--base-url", api_url, "--model", "some-model", "--retries", "0")
    assert code == 0, out + err
    assert "Tagged 2, errors 0 (1 already tagged, 1 skipped)." in out
    assert "two.md: has a second front matter block" in err

    for name in ("untagged.md", "empty.md"):
        frontmatter, _ = split_frontmatter(_read(inbox / name))
        assert frontmatter is not None
        assert frontmatter["tags"] == ["Python", "unit-test", "python"]
    assert _read(inbox / "untagged.md").endswith("# A\n\n" + "x" * 5000)
    assert _read(inbox / "tagged.md") == TAGGED
    assert _read(inbox / "plain.md") == NO_FRONTMATTER
    assert _read(inbox / "two.md") == TWO_BLOCKS

    path, auth, payload = next(r for r in _FakeChat.received if "Untagged" in json.dumps(r[2]))
    assert path == "/v1/chat/completions"
    assert auth is None
    assert payload["model"] == "some-model"
    assert "reasoning_effort" not in payload
    user = payload["messages"][1]["content"]
    assert user.startswith("Title: Untagged\n\n# A")
    assert len(user) < 2100  # only the start of the body


def test_dry_run_writes_nothing(inbox: Path, api_url: str) -> None:
    code, out, _ = _tag("--base-url", api_url, "--model", "m", "--dry-run")
    assert code == 0
    assert "Would tag 2, errors 0" in out
    assert _read(inbox / "untagged.md") == UNTAGGED


def test_force_and_options(inbox: Path, api_url: str) -> None:
    prompt = inbox.parent.parent / "prompt.txt"
    prompt.write_text("Tags in English.", encoding="utf-8")
    code, out, err = _tag(
        "--base-url",
        api_url,
        "--model",
        "m",
        "--api-key",
        "key",
        "--reasoning-effort",
        "none",
        "--prompt-file",
        str(prompt),
        "--force",
        "--concurrency",
        "3",
    )
    assert code == 0, out + err
    assert "Tagged 3, errors 0 (0 already tagged, 1 skipped)." in out
    frontmatter, _ = split_frontmatter(_read(inbox / "tagged.md"))
    assert frontmatter is not None
    assert frontmatter["tags"] == ["Python", "unit-test", "python"]
    _, auth, payload = _FakeChat.received[0]
    assert auth == "Bearer key"
    assert payload["reasoning_effort"] == "none"
    assert payload["messages"][0]["content"] == "Tags in English."


def test_retries_temporary_failures(
    inbox: Path, api_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chrome2foam.tagger.time.sleep", lambda _: None)
    _FakeChat.failures.extend([503, 429])
    code, out, _ = _tag("--base-url", api_url, "--model", "m", "--limit", "1")
    assert code == 0
    assert "Tagged 1, errors 0" in out
    assert len(_FakeChat.received) == 3


def test_does_not_retry_client_errors(inbox: Path, api_url: str) -> None:
    _FakeChat.failures.append(404)
    code, out, err = _tag("--base-url", api_url, "--model", "m", "--limit", "1")
    assert code == 0
    assert "Tagged 0, errors 1" in out
    assert "HTTP 404" in err
    assert len(_FakeChat.received) == 1


def test_model_is_required(inbox: Path) -> None:
    code, _, err = _tag("--base-url", "http://localhost:11434/v1")
    assert code == 1
    assert "CHROME2FOAM_TAG_MODEL" in err
    assert "--model" in err
    assert "curl http://localhost:11434/v1/models" in err


def test_base_url_is_required(inbox: Path) -> None:
    code, _, err = _tag("--model", "m")
    assert code == 1
    assert "CHROME2FOAM_TAG_BASE_URL" in err


@pytest.mark.parametrize(
    ("reply", "tags"),
    [
        ('["a", "b c"]', ["a", "b-c"]),
        ('Sure! ["#a", " a ", 3, ""]', ["a"]),
        ('<think>[not this]</think>\n["x"]', ["x"]),
    ],
)
def test_parse_tags(reply: str, tags: list[str]) -> None:
    assert parse_tags(reply) == tags


@pytest.mark.parametrize("reply", ["no array", "[broken", "[]", '{"tags": 1}', "[1, 2]"])
def test_parse_tags_fails(reply: str) -> None:
    with pytest.raises(TemporaryTagError):
        parse_tags(reply)


def test_keeps_crlf_in_body(inbox: Path, api_url: str) -> None:
    body = '# A\r\n\r\n```json\r\n{"a": 1}\r\n```\r\n'
    path = inbox / "untagged.md"
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("---\r\ntitle: CRLF\r\nsource: https://example.com/a\r\n---\r\n\r\n" + body)

    code, out, err = _tag("--base-url", api_url, "--model", "m")
    assert code == 0, out + err
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()
    assert text.endswith("---\n\n" + body)
    frontmatter, _ = split_frontmatter(text)
    assert frontmatter is not None
    assert frontmatter["tags"] == ["Python", "unit-test", "python"]
