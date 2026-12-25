"""Log redaction (ADR 2026-12-21 Decision 7, #127).

Secrets must never reach a log line, whichever target the service runs on. The redaction is
applied to the *formatted* output of every handler, so it also covers exception tracebacks and
``%``-style arguments. It is pattern-based and deliberately conservative: a false positive
costs a "[REDACTED]" in a log line, a false negative leaks a credential.

Covered: database URLs and conninfo passwords, ``password``/``token``/``secret``-style key=value
pairs, HTTP ``Bearer``/``Basic`` credentials, Google OAuth access tokens (``ya29.``), Databricks
personal access tokens (``dapi...``) and JWTs (``eyJ...``).
"""

from __future__ import annotations

import logging
import re

REDACTED = "[REDACTED]"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # scheme://user:secret@host -> keep the user and host, hide the secret
    (re.compile(r"(\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:)[^\s@]+(@)", re.IGNORECASE), r"\1" + REDACTED + r"\2"),
    # key=value or key: value for credential-named keys. The name may carry a prefix
    # (DB_PASSWORD, GITHUB_WEBHOOK_SECRET) and the key may be quoted (JSON, dict reprs).
    (
        re.compile(
            r"(?i)(password|passwd|secret|api[_-]?key|token)\b(\\?[\"']?\s*[=:]\s*)"
            r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|\\?[\"']?[^\s,;&\"'\\]+)"
        ),
        r"\1\2" + REDACTED,
    ),
    # HTTP credentials
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=\-]{8,}"), r"\1 " + REDACTED),
    # Known token shapes
    (re.compile(r"\bya29\.[A-Za-z0-9._\-]+"), REDACTED),
    (re.compile(r"\bdapi[0-9a-f]{20,}\b"), REDACTED),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"), REDACTED),
)


def redact(text: str) -> str:
    """Return ``text`` with every recognised secret replaced by ``[REDACTED]``."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def wrap_handler(handler: logging.Handler) -> bool:
    """Redact the formatted output of one handler. Returns False if it was already wrapped."""
    if getattr(handler, "_partyline_redacting", False):
        return False
    original_format = handler.format

    def format_redacted(record: logging.LogRecord) -> str:
        return redact(original_format(record))

    handler.format = format_redacted  # type: ignore[method-assign]
    handler._partyline_redacting = True  # type: ignore[attr-defined]
    return True


def install() -> int:
    """Wrap every handler on the root logger and on every named logger that has its own.

    uvicorn attaches its own handlers (access and error logs, which can carry query strings),
    so the named loggers are included. Returns the number of handlers newly wrapped. Call it
    after logging is configured; a logger that adds handlers later is not covered.
    """
    handlers: list[logging.Handler] = list(logging.getLogger().handlers)
    for logger in logging.Logger.manager.loggerDict.values():
        if isinstance(logger, logging.Logger):
            handlers.extend(logger.handlers)
    return sum(1 for handler in handlers if wrap_handler(handler))
