"""Database login-credential seam (ADR 2026-12-21-multi-host-portability, Decision 3).

Every connection to Postgres takes its password from here. The Lakebase OAuth mint is the
only piece that needs a cloud SDK, and that SDK is imported lazily, so ``password`` mode
(local development, docker compose, a plain VM) runs without ``databricks-sdk``.

Provider selection lives in :mod:`app.config` (``settings.db_auth``). This module supplies
the credential behind each mode. ``gcp-iam``, ``azure-entra`` and ``aws-rds-iam`` plug in
here when their targets land.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone

from .config import settings

log = logging.getLogger("partyline.dbauth")

# --------------------------------------------------------------------------- #
# Application version (shared by the Databricks client User-Agent and auth.py)
# --------------------------------------------------------------------------- #


def app_version() -> str:
    try:
        from .__version__ import __version__

        return __version__
    except ImportError:
        return "dev"


# --------------------------------------------------------------------------- #
# Password provider: static PGPASSWORD, no rotation
# --------------------------------------------------------------------------- #


def password_connect_kwargs() -> dict:
    """Static login secret for ``PARTYLINE_DB_AUTH=password``."""
    return {"password": os.environ.get("PGPASSWORD", "")}


# --------------------------------------------------------------------------- #
# Lakebase provider: OAuth credential from postgres.generate_database_credential
# --------------------------------------------------------------------------- #

_workspace_client = None
_ws_lock = threading.Lock()

# Cached Lakebase credential. Minting hits the Databricks control plane, so without a
# cache every physical connection open (pool fill, max_lifetime recycle, listener
# reconnect) would make a blocking, un-timed control-plane call — coupling DB
# availability to control-plane latency. The credential is a bearer token reusable until
# it expires (~1h, only used at Postgres login), so mint once and reuse until near expiry.
_token_lock = threading.Lock()
_cached_token: str | None = None
_cached_token_exp: float = 0.0  # monotonic-clock deadline; 0.0 = nothing cached
_TOKEN_SAFETY_MARGIN_SECS = 300.0  # refresh this long before the real expiry
_TOKEN_FALLBACK_TTL_SECS = 600.0  # used when expiration_time is missing/unparseable


def _ws():
    global _workspace_client
    with _ws_lock:
        if _workspace_client is None:
            from databricks.sdk import WorkspaceClient

            # product/product_version become the User-Agent on every control-plane
            # call (Lakebase credential mints) — tagged in workspace audit logs.
            _workspace_client = WorkspaceClient(product="partyline", product_version=app_version())
        return _workspace_client


def _credential_ttl(expiration_time: str | None) -> float:
    """Seconds to cache a credential: (expiry - now) minus a safety margin.

    Falls back to a short TTL if the timestamp is absent or unparseable, so a bad value
    means "mint more often", never "reuse an expired token".
    """
    if not expiration_time:
        return _TOKEN_FALLBACK_TTL_SECS
    try:
        exp = datetime.fromisoformat(expiration_time.replace("Z", "+00:00"))
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        secs = (exp - datetime.now(timezone.utc)).total_seconds() - _TOKEN_SAFETY_MARGIN_SECS
        return max(secs, 0.0)
    except (ValueError, TypeError):
        return _TOKEN_FALLBACK_TTL_SECS


def mint_lakebase_token() -> str:
    """Return a Lakebase-scoped OAuth credential for Postgres login, cached until expiry.

    Must be a database credential from ``postgres.generate_database_credential`` (a
    workspace-scoped OAuth token would be rejected at Postgres login). Cached so the
    control-plane mint stays off the per-connection hot path (see cache constants above).
    """
    global _cached_token, _cached_token_exp
    with _token_lock:
        if _cached_token and time.monotonic() < _cached_token_exp:
            return _cached_token
    # Mint outside the lock so a slow control-plane call can't block other threads' cache
    # hits; a brief window where two threads both mint is harmless (last write wins).
    log.debug("Minting Lakebase OAuth credential for endpoint=%s", settings.endpoint_name)
    cred = _ws().postgres.generate_database_credential(endpoint=settings.endpoint_name)
    # getattr, not attribute access: older databricks-sdk builds (the version pinned in
    # the deployed app) have no `expiration_time` on DatabaseCredential — a hard access
    # raises AttributeError, which previously broke every connection and crashed startup.
    ttl = _credential_ttl(getattr(cred, "expiration_time", None))
    with _token_lock:
        _cached_token = cred.token
        _cached_token_exp = time.monotonic() + ttl
    log.debug("Lakebase credential minted; cached for %.0fs", ttl)
    return cred.token


# --------------------------------------------------------------------------- #
# GCP Cloud SQL IAM provider: OAuth access token as the Postgres password (#126)
# --------------------------------------------------------------------------- #
#
# The login password is an access token for the runtime service account, minted from
# Application Default Credentials. On Cloud Run those are the service account's metadata
# credentials, so no key file or stored database password is involved. The Cloud SQL
# server checks that the token's principal is an IAM database user (PGUSER) with
# cloudsql.instances.login. That is a server-side grant, not something this module checks.

GCP_SQL_LOGIN_SCOPE = "https://www.googleapis.com/auth/sqlservice.login"

_gcp_lock = threading.Lock()
_gcp_credentials = None
_cached_gcp_token: str | None = None
_cached_gcp_token_exp: float = 0.0  # monotonic-clock deadline; 0.0 = nothing cached


def _default_gcp_credentials():
    """Application Default Credentials scoped for Cloud SQL IAM login.

    Raises ``google.auth.exceptions.DefaultCredentialsError`` when none are available. The
    caller then fails the connection; nothing falls back to a password.
    """
    import google.auth

    creds, _project = google.auth.default(scopes=[GCP_SQL_LOGIN_SCOPE])
    return creds


# Indirection so tests can supply credentials without ADC. Production never reassigns it.
_gcp_credentials_source = _default_gcp_credentials


def _gcp_credential_ttl(expiry) -> float:
    """Seconds to cache a GCP token: (expiry - now) minus the safety margin.

    google-auth stores ``expiry`` as a naive UTC datetime. Missing expiry falls back to the
    short TTL, so a bad value means "mint more often", never "reuse an expired token".
    """
    if expiry is None:
        return _TOKEN_FALLBACK_TTL_SECS
    exp = expiry if expiry.tzinfo is not None else expiry.replace(tzinfo=timezone.utc)
    secs = (exp - datetime.now(timezone.utc)).total_seconds() - _TOKEN_SAFETY_MARGIN_SECS
    return max(secs, 0.0)


def mint_gcp_iam_token() -> str:
    """Return a Cloud SQL IAM access token for Postgres login, cached until near expiry.

    Fails closed: when no credential can be obtained or refreshed, this raises. It never
    returns a stale or empty token.
    """
    global _gcp_credentials, _cached_gcp_token, _cached_gcp_token_exp
    with _gcp_lock:
        if _cached_gcp_token and time.monotonic() < _cached_gcp_token_exp:
            return _cached_gcp_token
        if _gcp_credentials is None:
            _gcp_credentials = _gcp_credentials_source()
        creds = _gcp_credentials
    # Refresh outside the lock, as the Lakebase path does: a metadata-server call must not
    # block other threads' cache hits. Two threads may refresh at once; last write wins.
    from google.auth.transport.requests import Request

    creds.refresh(Request())
    token = creds.token
    if not token:
        raise RuntimeError("GCP credential refresh returned no access token")
    ttl = _gcp_credential_ttl(getattr(creds, "expiry", None))
    with _gcp_lock:
        _cached_gcp_token = token
        _cached_gcp_token_exp = time.monotonic() + ttl
    log.debug("Cloud SQL IAM token minted; cached for %.0fs", ttl)
    return token


# --------------------------------------------------------------------------- #
# Dispatch: one login credential per resolved provider
# --------------------------------------------------------------------------- #


def mint_database_credential() -> str:
    """Login credential for the provider selected by ``PARTYLINE_DB_AUTH``.

    Never falls back to a different provider. A mode that has no OAuth credential (such as
    ``password``) is a programming error, not a silent fallback.
    """
    mode = settings.db_auth
    if mode == "gcp-iam":
        return mint_gcp_iam_token()
    if mode == "lakebase":
        return mint_lakebase_token()
    raise RuntimeError(f"no OAuth credential provider for PARTYLINE_DB_AUTH={mode}")


def login_password() -> str:
    """The password to present at Postgres login for the resolved mode."""
    mode = settings.db_auth
    if mode == "password":
        return password_connect_kwargs()["password"]
    if mode in ("lakebase", "gcp-iam"):
        return mint_database_credential()
    raise RuntimeError(f"no credential provider for PARTYLINE_DB_AUTH={mode!r}")
