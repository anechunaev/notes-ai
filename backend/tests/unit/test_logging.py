import json
import logging

from notes_ai.obs.logging import (
    REDACTED,
    bind_context,
    configure_logging,
    get_logger,
    redact_secrets,
)


def test_redact_nested():
    out = redact_secrets(None, "info", {"token": "t", "args": {"Authorization": "x", "q": 1}})
    assert out == {"token": REDACTED, "args": {"Authorization": REDACTED, "q": 1}}


def test_token_counts_are_not_redacted():
    out = redact_secrets(None, "info", {"tokens_in": 3, "tokens_out": 4, "csrf_token": "c"})
    assert out == {"tokens_in": 3, "tokens_out": 4, "csrf_token": REDACTED}


def test_json_lines_carry_context(capsys):
    configure_logging("test", "INFO")
    bind_context(run_id="r1")
    get_logger("x").info("hello", password="secret", n=3)
    logging.getLogger("uvicorn.error").warning("from stdlib")
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[0]["event"] == "hello"
    assert lines[0]["service"] == "test" and lines[0]["run_id"] == "r1"
    assert lines[0]["password"] == REDACTED and lines[0]["n"] == 3
    assert lines[1]["event"] == "from stdlib" and lines[1]["service"] == "test"
