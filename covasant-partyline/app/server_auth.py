"""Pluggable fail-closed server authentication for non-Databricks hosting (#117).

Select with `PARTYLINE_AUTH_MODE`:
- `databricks-proxy` (default when `strong_databricks_runtime` is true): Databricks Apps
  reverse proxy gates all routes; identity comes from `x-forwarded-email` /
  `x-forwarded-preferred-username`.
- `bearer`: requires `Authorization: Bearer <token>` matching one of the comma-separated
  tokens in `PARTYLINE_API_TOKENS` (constant-time compare). Startup fails if empty.
- `trusted-proxy`: accepts an explicit upstream proxy identity header
  (`PARTYLINE_TRUSTED_PROXY_EMAIL_HEADER`, default `x-goog-authenticated-user-email` for IAP
  or configured for EasyAuth/ALB). Never reads plain `x-forwarded-*` unless explicitly set.
- `none`: local development only; requires `PARTYLINE_ALLOW_INSECURE_NO_AUTH=1`.

Public paths exempted from bearer/proxy enforcement:
- `/api/health`
- `/api/webhooks/github` (verified independently via `GITHUB_WEBHOOK_SECRET` HMAC)
"""
from __future__ import annotations

import hmac
import os
from typing import Mapping

from fastapi import Request
from starlette.responses import JSONResponse

from .config import ConfigInvalid, strong_databricks_runtime

VALID_MODES = frozenset({"databricks-proxy", "bearer", "trusted-proxy", "none"})
PUBLIC_PATHS = frozenset({"/api/health", "/api/webhooks/github"})


def resolve_auth_mode(env: Mapping[str, str] | None = None) -> str:
    """Resolve and validate `PARTYLINE_AUTH_MODE`. Raises `ConfigInvalid` on bad config."""
    e = env if env is not None else os.environ
    raw = (e.get("PARTYLINE_AUTH_MODE") or "").strip().lower()
    if not raw:
        return "databricks-proxy" if strong_databricks_runtime(e) else "none"
    if raw not in VALID_MODES:
        raise ConfigInvalid(
            f"PARTYLINE_AUTH_MODE={raw!r} is invalid; expected one of {sorted(VALID_MODES)}"
        )
    if raw == "bearer" and not _bearer_tokens(e):
        raise ConfigInvalid("PARTYLINE_AUTH_MODE=bearer requires non-empty PARTYLINE_API_TOKENS")
    if raw == "none" and raw == (e.get("PARTYLINE_AUTH_MODE") or "").strip().lower():
        if e.get("PARTYLINE_ALLOW_INSECURE_NO_AUTH") != "1":
            raise ConfigInvalid(
                "PARTYLINE_AUTH_MODE=none requires PARTYLINE_ALLOW_INSECURE_NO_AUTH=1 (local dev only)"
            )
    return raw


def _bearer_tokens(env: Mapping[str, str]) -> list[str]:
    raw = env.get("PARTYLINE_API_TOKENS") or ""
    return [t.strip() for t in raw.split(",") if t.strip()]


def _extract_bearer(headers: Mapping[str, str]) -> str | None:
    auth = headers.get("authorization") or headers.get("Authorization") or ""
    if not auth.lower().startswith("bearer "):
        return None
    token = auth[7:].strip()
    return token or None


def check_request(
    path: str,
    headers: Mapping[str, str],
    env: Mapping[str, str] | None = None,
) -> JSONResponse | None:
    """Return a 401 JSONResponse if the request is unauthorized, else None."""
    e = env if env is not None else os.environ
    if path in PUBLIC_PATHS:
        return None
    if not (path.startswith("/api/") or path.startswith("/mcp")):
        return None

    mode = resolve_auth_mode(e)
    if mode in ("databricks-proxy", "none"):
        return None

    if mode == "bearer":
        token = _extract_bearer(headers)
        if not token:
            return JSONResponse({"detail": "missing bearer token"}, status_code=401)
        valid = _bearer_tokens(e)
        if not any(hmac.compare_digest(token, v) for v in valid):
            return JSONResponse({"detail": "invalid bearer token"}, status_code=401)
        return None

    if mode == "trusted-proxy":
        hdr = (e.get("PARTYLINE_TRUSTED_PROXY_EMAIL_HEADER") or "x-goog-authenticated-user-email").strip().lower()
        val = (headers.get(hdr) or "").strip()
        if not val:
            return JSONResponse({"detail": f"missing trusted proxy identity header ({hdr})"}, status_code=401)
        return None

    return JSONResponse({"detail": "authentication misconfigured"}, status_code=401)


def trusted_proxy_email(headers: Mapping[str, str], env: Mapping[str, str] | None = None) -> str | None:
    """Extract normalized email from the configured trusted-proxy header (e.g., GCP IAP)."""
    e = env if env is not None else os.environ
    if resolve_auth_mode(e) != "trusted-proxy":
        return None
    hdr = (e.get("PARTYLINE_TRUSTED_PROXY_EMAIL_HEADER") or "x-goog-authenticated-user-email").strip().lower()
    raw = (headers.get(hdr) or "").strip()
    if not raw:
        return None
    # Google IAP formats emails as "accounts.google.com:user@example.com"
    if ":" in raw and "@" in raw.split(":", 1)[1]:
        raw = raw.split(":", 1)[1]
    return raw.lower() or None


async def enforce_auth(request: Request, call_next):
    denied = check_request(request.url.path, request.headers)
    if denied is not None:
        return denied
    return await call_next(request)
