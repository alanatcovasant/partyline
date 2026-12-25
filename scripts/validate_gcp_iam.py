#!/usr/bin/env python3
"""Validate the GCP Cloud SQL IAM provider (issue #126, ADR 2026-12-21 Decision 3).

Default run (no GCP needed): exercises the real config and token code with injected
credentials. Checks that PARTYLINE_DB_AUTH=gcp-iam resolves and validates without a password,
that missing settings and unverified TLS are refused, that the token is the login password and
is cached, and that the provider fails closed with no credentials and never falls back to a
Lakebase mint.

--live (needs the GCP setup below): mints a real token with Application Default Credentials and
logs in to the Cloud SQL instance as PGUSER. Server-side prerequisites, none of them automated
by the app:
  - instance database flag cloudsql.iam_authentication=on
  - an IAM database user for the runtime service account, created with
      gcloud sql users create <name> --instance=<instance> --type=cloud_iam_service_account
    (PGUSER must be the name it reports)
  - roles/cloudsql.instanceUser on the service account, for cloudsql.instances.login
    (roles/cloudsql.client alone is not enough for IAM login; scripts/bootstrap_iam_dev.sh grants both)
  - database privileges for that IAM user (granted by the owner role, as with the app role)

Env for --live: PGHOST (an IP or hostname reachable from this machine, or a /cloudsql socket
inside Cloud Run), PGUSER, PGDATABASE, optional PGPORT (default 5432), PGSSLMODE (default
require), PGNEG_USER (a user that must NOT accept the token; default postgres).

Prints one PASS/FAIL line per case; exits non-zero on any failure.
"""
from __future__ import annotations

import os
import pathlib
import sys
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "covasant-partyline"))

RELEVANT_ENV = (
    "PARTYLINE_DB_AUTH", "PGHOST", "PGUSER", "PGDATABASE", "PGSSLMODE", "PGPASSWORD", "PGPORT",
    "ENDPOINT_NAME", "PARTYLINE_LOCAL", "PARTYLINE_DB_ALLOW_INSECURE_NONLOOPBACK",
)
EXAMPLE_ENV = {
    "PARTYLINE_DB_AUTH": "gcp-iam",
    "PGHOST": "/cloudsql/example-project:us-east4:partyline-dev",
    "PGUSER": "partyline-dev-run@example-project.iam",
    "PGDATABASE": "partyline",
    "PGSSLMODE": "require",
}

failures = 0
cases_run = 0


def case(name: str, ok: bool, detail: str = "") -> None:
    global failures, cases_run
    cases_run += 1
    if ok:
        print(f"PASS {name}")
    else:
        failures += 1
        print(f"FAIL {name}" + (f" -- {detail}" if detail else ""))


class FakeCreds:
    """google-auth stand-in. ``expiry`` is naive UTC, as google-auth stores it."""

    def __init__(self, token, expiry):
        self.token = token
        self.expiry = expiry
        self.refreshes = 0

    def refresh(self, request):
        self.refreshes += 1


def _naive_utc_in(seconds: float) -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=seconds)


def _clear_env(os_env) -> None:
    for name in RELEVANT_ENV:
        os_env.pop(name, None)


def _reset_dbauth(dbauth) -> None:
    dbauth._gcp_credentials = None
    dbauth._cached_gcp_token = None
    dbauth._cached_gcp_token_exp = 0.0


def local_cases() -> None:
    from app import dbauth
    from app.config import ConfigInvalid, resolve_db_auth, validate_postgres

    # The token cases read the live environment (settings.db_auth), so select the provider there.
    _clear_env(os.environ)
    os.environ.update(EXAMPLE_ENV)

    # Configuration
    case("gcp-iam resolves and validates with the Cloud Run socket, TLS required, no PGPASSWORD",
         resolve_db_auth(EXAMPLE_ENV) == "gcp-iam" and validate_postgres(EXAMPLE_ENV, "gcp-iam") is None)

    try:
        validate_postgres({k: v for k, v in EXAMPLE_ENV.items() if k != "PGUSER"}, "gcp-iam")
        refused_without_user = False
    except ConfigInvalid as exc:
        refused_without_user = "PGUSER" in str(exc)
    case("gcp-iam without PGUSER is refused (negative)", refused_without_user)

    try:
        validate_postgres(dict(EXAMPLE_ENV, PGHOST="10.0.0.5", PGSSLMODE="disable"), "gcp-iam")
        refused_cleartext = False
    except ConfigInvalid as exc:
        refused_cleartext = "PGSSLMODE" in str(exc)
    case("gcp-iam over unverified TLS to a network host is refused (negative)", refused_cleartext)

    try:
        resolve_db_auth({"PARTYLINE_DB_AUTH": "azure-entra"})
        azure_refused = False
    except ConfigInvalid as exc:
        azure_refused = "#120" in str(exc)
    case("a still-pending mode (azure-entra) is refused with its issue (negative)", azure_refused)

    # Token minting
    _reset_dbauth(dbauth)
    creds = FakeCreds("tok-1", _naive_utc_in(3600))
    dbauth._gcp_credentials_source = lambda: creds
    first = dbauth.mint_database_credential()
    second = dbauth.mint_database_credential()
    case("minted token is the login password and is cached until near expiry",
         first == second == "tok-1" and creds.refreshes == 1,
         f"token={first!r} refreshes={creds.refreshes}")

    _reset_dbauth(dbauth)
    near = FakeCreds("tok-near", _naive_utc_in(180))  # inside the 5-minute margin
    dbauth._gcp_credentials_source = lambda: near
    dbauth.mint_database_credential()
    dbauth.mint_database_credential()
    case("a token inside the safety margin is never reused (negative)", near.refreshes == 2,
         f"refreshes={near.refreshes}")

    # Fail closed
    _reset_dbauth(dbauth)

    def no_adc():
        raise RuntimeError("could not find Application Default Credentials")

    dbauth._gcp_credentials_source = no_adc

    def lakebase_must_not_run():
        raise AssertionError("gcp-iam fell back to a Lakebase mint")

    dbauth.mint_lakebase_token = lakebase_must_not_run
    try:
        dbauth.mint_database_credential()
        failed_closed = False
    except RuntimeError as exc:
        failed_closed = "Application Default Credentials" in str(exc)
    except AssertionError:
        failed_closed = False
    case("no credentials fail closed with no fallback to Lakebase or a password (negative)", failed_closed)


def live_cases() -> None:
    import psycopg

    from app import dbauth

    host = os.environ.get("PGHOST", "")
    user = os.environ.get("PGUSER", "")
    database = os.environ.get("PGDATABASE", "")
    port = os.environ.get("PGPORT", "5432")
    sslmode = os.environ.get("PGSSLMODE", "require")
    neg_user = os.environ.get("PGNEG_USER", "postgres")
    missing = [n for n, v in (("PGHOST", host), ("PGUSER", user), ("PGDATABASE", database)) if not v]
    if missing:
        case("live settings present", False, "missing " + ", ".join(missing))
        return

    _reset_dbauth(dbauth)
    try:
        token = dbauth.mint_gcp_iam_token()
        minted = True
    except Exception as exc:  # noqa: BLE001 - report any credential failure as the case detail
        minted = False
        token_error = f"{type(exc).__name__}: {str(exc)[:160]}"
    case("Application Default Credentials mint a Cloud SQL token", minted,
         "" if minted else token_error)
    if not minted:
        return

    try:
        with psycopg.connect(host=host, port=port, dbname=database, user=user, password=token,
                             sslmode=sslmode, connect_timeout=10) as conn:
            current = conn.execute("select current_user").fetchone()[0]
        logged_in = True
        login_error = ""
    except psycopg.Error as exc:
        logged_in = False
        current = None
        login_error = f"{type(exc).__name__}: {str(exc).strip()[:200]}"
    case(f"IAM login as {user} succeeds and current_user matches",
         logged_in and str(current).lower() == user.lower(),
         login_error or f"current_user={current!r}")

    try:
        with psycopg.connect(host=host, port=port, dbname=database, user=user, password="not-a-token",
                             sslmode=sslmode, connect_timeout=10):
            wrong_token_refused = False
    except psycopg.OperationalError:
        wrong_token_refused = True
    case("a wrong password for the IAM user is refused (negative)", wrong_token_refused)

    try:
        with psycopg.connect(host=host, port=port, dbname=database, user=neg_user, password=token,
                             sslmode=sslmode, connect_timeout=10):
            other_user_refused = False
    except psycopg.OperationalError:
        other_user_refused = True
    case(f"the IAM token is refused for a non-IAM user {neg_user} (negative)", other_user_refused)


def main() -> int:
    local_cases()
    if "--live" in sys.argv:
        live_cases()
        mode = "local + live"
    else:
        print("SKIP live cases: run with --live on a machine with Application Default Credentials "
              "and the IAM setup in the module docstring (#125, #126)")
        mode = "local only"

    print("---")
    if failures == 0:
        print(f"RESULT: all {cases_run} cases PASS ({mode})")
        return 0
    print(f"RESULT: {failures} of {cases_run} case(s) FAIL ({mode})")
    return 1


if __name__ == "__main__":
    sys.exit(main())
