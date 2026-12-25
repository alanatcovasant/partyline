"""Log redaction (#127, ADR Decision 7). Unit tests: no database, no network.

Every secret below is a made-up value. Each negative asserts the value is gone, and each positive
asserts the surrounding text survives, so an over-eager pattern cannot pass by erasing everything.
"""

from __future__ import annotations

import io
import logging

import pytest

from app import redact
from app.redact import REDACTED, redact as redact_text

SECRETS = {
    "url_password": "pw-url-SEEDED-1",
    "kv_password": "pw-kv-SEEDED-2",
    "token": "tok-SEEDED-3",
    "bearer": "bearer-SEEDED-4xyz",
    "google": "ya29.SEEDED5abc",
    "databricks": "dapi" + "a1" * 12,
    "jwt": "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.SEEDEDsig6",
}


@pytest.mark.parametrize(
    "line, secret",
    [
        (f"connecting postgresql://partyline:{SECRETS['url_password']}@db.internal:5432/partyline", SECRETS["url_password"]),
        (f"conninfo host=db dbname=partyline password={SECRETS['kv_password']} sslmode=require", SECRETS["kv_password"]),
        (f"PGPASSWORD={SECRETS['kv_password']} started", SECRETS["kv_password"]),
        (f"retrying with token={SECRETS['token']}", SECRETS["token"]),
        (f"access_token: \"{SECRETS['token']}\"", SECRETS["token"]),
        (f"x-forwarded-access-token={SECRETS['token']}", SECRETS["token"]),
        (f"Authorization: Bearer {SECRETS['bearer']}", SECRETS["bearer"]),
        (f"credential {SECRETS['google']} refreshed", SECRETS["google"]),
        (f"pat {SECRETS['databricks']} used", SECRETS["databricks"]),
        (f"jwt {SECRETS['jwt']} verified", SECRETS["jwt"]),
        # Quoted keys: JSON bodies and dict reprs
        (f'{{"password": "{SECRETS["kv_password"]}", "user": "x"}}', SECRETS["kv_password"]),
        (f"{{'access_token': '{SECRETS['token']}'}}", SECRETS["token"]),
        (f'body="{{\\"client_secret\\": \\"{SECRETS["token"]}\\"}}"', SECRETS["token"]),
        (f'{{"password": "quo\\"te{SECRETS["kv_password"]}"}}', SECRETS["kv_password"]),
        (f'truncated {{"password": "{SECRETS["kv_password"]}', SECRETS["kv_password"]),
        # Prefixed names: environment variables
        (f"DB_PASSWORD={SECRETS['kv_password']}", SECRETS["kv_password"]),
        (f"PARTYLINE_TOKEN={SECRETS['token']}", SECRETS["token"]),
        (f"GITHUB_WEBHOOK_SECRET: {SECRETS['token']}", SECRETS["token"]),
    ],
)
def test_secret_is_removed_from_log_text(line, secret):
    out = redact_text(line)
    assert secret not in out, f"secret leaked: {out!r}"
    assert REDACTED in out


@pytest.mark.parametrize(
    "line",
    [
        "Archived 5 and deleted 5 messages older than 30 days",
        "agent_id=alan_partyline_1 message_type=status",
        "GET /api/messages?limit=20 200 OK",
        "connecting to host db.internal port 5432 as user partyline",
        "token_count=7 tokens=5 secret_name=partyline-dev-db-password",
        '{"summary": "rotate the password today", "id": 5}',
    ],
)
def test_ordinary_log_text_is_unchanged(line):
    assert redact_text(line) == line


def test_url_keeps_the_user_and_host_for_debugging():
    out = redact_text("postgresql://partyline:hunter2@db.internal:5432/partyline")
    assert out == f"postgresql://partyline:{REDACTED}@db.internal:5432/partyline"


def test_redaction_is_idempotent():
    once = redact_text(f"token={SECRETS['token']}")
    assert redact_text(once) == once


# --------------------------------------------------------------------------- #
# Handlers: the formatted output is what is redacted
# --------------------------------------------------------------------------- #


def _logger_with_stream(name: str):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logger = logging.getLogger(name)
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    return logger, stream, handler


def test_secret_in_a_format_argument_is_redacted():
    logger, stream, _ = _logger_with_stream("redact.args")
    redact.wrap_handler(logger.handlers[0])
    logger.info("retry with %s", f"token={SECRETS['token']}")
    assert SECRETS["token"] not in stream.getvalue()
    assert REDACTED in stream.getvalue()


def test_secret_in_an_exception_traceback_is_redacted():
    logger, stream, _ = _logger_with_stream("redact.tb")
    redact.wrap_handler(logger.handlers[0])
    try:
        raise RuntimeError(f"login failed for postgresql://u:{SECRETS['url_password']}@h/db")
    except RuntimeError:
        logger.exception("connect failed")
    assert SECRETS["url_password"] not in stream.getvalue()
    assert "connect failed" in stream.getvalue()


def test_wrapping_twice_is_a_no_op():
    logger, _, handler = _logger_with_stream("redact.twice")
    assert redact.wrap_handler(handler) is True
    assert redact.wrap_handler(handler) is False


def test_install_covers_named_loggers_with_their_own_handlers():
    # uvicorn attaches handlers to its own named loggers; those must be covered too.
    logger, stream, _ = _logger_with_stream("redact.uvicorn_like")
    redact.install()
    logger.info(f"GET /cb?token={SECRETS['token']}")
    assert SECRETS["token"] not in stream.getvalue()
