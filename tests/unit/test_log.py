"""Unit tests for review_agent.log: JSON output, redaction and request-ID context."""

import io
import json
import logging
import sys
import time

import pytest

from review_agent.log import (
    REDACTED,
    bind_request_id,
    clear_request_context,
    configure_logging,
    get_logger,
    redact_text,
)
from review_agent.settings import LogFormat, Settings

GITHUB_TOKEN = "ghs_" + "a" * 36
ANTHROPIC_KEY = "sk-ant-api03-" + "b" * 40


def _configure_json() -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql://u:p@localhost/db",
        log_format=LogFormat.JSON,
        log_level="DEBUG",
    )
    configure_logging(settings)


def _last_json_line(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert lines, "expected at least one log line"
    parsed: dict[str, object] = json.loads(lines[-1])
    return parsed


def test_log_lines_are_json_with_level_timestamp_and_event(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _configure_json()

    get_logger("test").info("run_started", run_id=42)

    line = _last_json_line(capsys)
    assert line["event"] == "run_started"
    assert line["run_id"] == 42
    assert line["level"] == "info"
    assert str(line["timestamp"]).endswith("Z")


def test_sensitive_keys_are_redacted_but_token_counts_are_kept(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _configure_json()

    get_logger("test").info(
        "llm_call",
        api_key="plain-secret",
        access_token="plain-secret",
        headers={"Authorization": "plain-secret", "Accept": "json"},
        input_tokens=1200,
    )

    line = _last_json_line(capsys)
    assert line["api_key"] == REDACTED
    assert line["access_token"] == REDACTED
    assert line["headers"] == {"Authorization": REDACTED, "Accept": "json"}
    assert line["input_tokens"] == 1200
    assert "plain-secret" not in json.dumps(line)


def test_secret_shaped_values_are_scrubbed_from_free_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _configure_json()

    get_logger("test").warning(f"call failed with {GITHUB_TOKEN} and {ANTHROPIC_KEY}")

    output = json.dumps(_last_json_line(capsys))
    assert GITHUB_TOKEN not in output
    assert ANTHROPIC_KEY not in output


def test_stdlib_library_logs_are_json_and_redacted(capsys: pytest.CaptureFixture[str]) -> None:
    _configure_json()

    logging.getLogger("sqlalchemy.engine").warning(
        "connect to postgresql://admin:hunter2@db:5432/app failed",
    )

    line = _last_json_line(capsys)
    assert line["logger"] == "sqlalchemy.engine"
    assert "hunter2" not in str(line["event"])
    assert REDACTED in str(line["event"])


def test_exception_tracebacks_are_redacted(capsys: pytest.CaptureFixture[str]) -> None:
    _configure_json()

    try:
        raise RuntimeError(f"GitHub rejected {GITHUB_TOKEN}")
    except RuntimeError:
        get_logger("test").exception("publish_failed")

    line = _last_json_line(capsys)
    assert "RuntimeError" in str(line["exception"])
    assert GITHUB_TOKEN not in json.dumps(line)


def test_bound_request_id_appears_on_every_line(capsys: pytest.CaptureFixture[str]) -> None:
    _configure_json()
    request_id = bind_request_id("abc-123")

    get_logger("test").info("first")
    get_logger("test").info("second")

    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.strip()]
    assert request_id == "abc-123"
    assert [line["request_id"] for line in lines] == ["abc-123", "abc-123"]


@pytest.mark.parametrize(
    "incoming",
    [None, "", "evil\nINFO fake line", '{"event":"forged"}', "x" * 129],
)
def test_unsafe_or_missing_request_ids_are_replaced(incoming: str | None) -> None:
    request_id = bind_request_id(incoming)

    assert request_id != incoming
    assert len(request_id) == 32
    assert request_id.isalnum()


def test_clear_request_context_removes_the_request_id(capsys: pytest.CaptureFixture[str]) -> None:
    _configure_json()
    bind_request_id("abc-123")
    clear_request_context()

    get_logger("test").info("after_request")

    assert "request_id" not in _last_json_line(capsys)


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("token ghp_" + "c" * 36, "ghp_" + "c" * 36),
        ("pat github_pat_" + "d" * 40, "github_pat_" + "d" * 40),
        ("key sk-proj-" + "e" * 40, "sk-proj-" + "e" * 40),
        ("google AIza" + "f" * 35, "AIza" + "f" * 35),
        ("google AQ." + "g_-1" * 12, "AQ." + "g_-1" * 12),
        ("Authorization: Bearer abc.def.ghi", "abc.def.ghi"),
        ("redis://user:s3cret@cache:6379", "s3cret"),
        (
            "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----",
            "MIIE",
        ),
    ],
)
def test_redact_text_patterns(text: str, secret: str) -> None:
    redacted = redact_text(text)

    assert secret not in redacted
    assert REDACTED in redacted


def test_log_output_follows_stdout_when_it_is_replaced_after_configuration(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_json()
    replacement = io.StringIO()
    monkeypatch.setattr(sys, "stdout", replacement)

    get_logger("test").info("after_swap")

    assert '"event": "after_swap"' in replacement.getvalue()
    assert "after_swap" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "name", ["sqlalchemy.engine", "httpx", "httpcore", "httpx2", "httpcore2", "anthropic"]
)
def test_leaky_library_loggers_stay_at_warning_even_when_debugging(name: str) -> None:
    _configure_json()  # configures the root logger at DEBUG

    assert logging.getLogger(name).getEffectiveLevel() == logging.WARNING


def test_redact_text_leaves_ordinary_text_alone() -> None:
    text = "review of PR 12 at https://github.com/acme/repo took 41s, 1200 input_tokens"

    assert redact_text(text) == text


def test_redacting_a_long_dotted_word_is_quick() -> None:
    started = time.thread_time()

    redact_text("a." * 120_000)

    assert time.thread_time() - started < 1
