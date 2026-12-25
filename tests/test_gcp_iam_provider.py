"""GCP Cloud SQL IAM provider (#126, ADR 2026-12-21 Decision 3).

Unit tests only: no GCP, no database. Credentials are injected through
``dbauth._gcp_credentials_source``, so the tests never touch Application Default Credentials.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

from app import dbauth
from app.config import ConfigInvalid, Settings, resolve_db_auth, validate_postgres

GCP_ENV = {
    "PARTYLINE_DB_AUTH": "gcp-iam",
    "PGHOST": "/cloudsql/example-project:us-east4:partyline-dev",
    "PGUSER": "partyline-dev-run@example-project.iam",
    "PGDATABASE": "partyline",
    "PGSSLMODE": "require",
}
RELEVANT_ENV = (
    "PARTYLINE_DB_AUTH", "PGHOST", "PGUSER", "PGDATABASE", "PGSSLMODE", "PGPASSWORD", "PGPORT",
    "ENDPOINT_NAME", "PARTYLINE_LOCAL", "PARTYLINE_DB_ALLOW_INSECURE_NONLOOPBACK",
)


class FakeCreds:
    """Stands in for google-auth credentials. ``expiry`` is naive UTC, as google-auth stores it."""

    def __init__(self, tokens, expiries):
        self.refreshes = 0
        self._tokens = list(tokens)
        self._expiries = list(expiries)
        self.token = None
        self.expiry = None

    def refresh(self, request):  # the transport request is not used by the fake
        self.refreshes += 1
        self.token = self._tokens.pop(0) if self._tokens else None
        self.expiry = self._expiries.pop(0) if self._expiries else None


def _in(seconds: float) -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=seconds)


@pytest.fixture
def gcp_env(monkeypatch):
    for name in RELEVANT_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in GCP_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(dbauth, "_gcp_credentials", None)
    monkeypatch.setattr(dbauth, "_cached_gcp_token", None)
    monkeypatch.setattr(dbauth, "_cached_gcp_token_exp", 0.0)
    return monkeypatch


def _use_creds(monkeypatch, creds):
    monkeypatch.setattr(dbauth, "_gcp_credentials_source", lambda: creds)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def test_gcp_iam_is_a_served_mode():
    assert resolve_db_auth({"PARTYLINE_DB_AUTH": "gcp-iam"}) == "gcp-iam"


def test_gcp_iam_validates_without_a_database_password():
    # Positive: the socket path Cloud Run uses, with TLS required and no PGPASSWORD at all.
    validate_postgres(dict(GCP_ENV), "gcp-iam")


@pytest.mark.parametrize("missing", ["PGUSER", "PGDATABASE", "PGHOST"])
def test_gcp_iam_requires_each_connection_setting(missing):
    env = {k: v for k, v in GCP_ENV.items() if k != missing}
    with pytest.raises(ConfigInvalid, match=missing):
        validate_postgres(env, "gcp-iam")


def test_gcp_iam_refuses_unverified_tls_to_a_network_host():
    env = dict(GCP_ENV, PGHOST="10.0.0.5", PGSSLMODE="disable")
    with pytest.raises(ConfigInvalid, match="PGSSLMODE"):
        validate_postgres(env, "gcp-iam")


# --------------------------------------------------------------------------- #
# Token minting
# --------------------------------------------------------------------------- #


def test_token_from_credentials_is_the_login_password(gcp_env):
    creds = FakeCreds(tokens=["tok-1"], expiries=[_in(3600)])
    _use_creds(gcp_env, creds)
    assert dbauth.mint_database_credential() == "tok-1"
    assert creds.refreshes == 1


def test_token_is_reused_until_near_expiry(gcp_env):
    creds = FakeCreds(tokens=["tok-1", "tok-2"], expiries=[_in(3600), _in(3600)])
    _use_creds(gcp_env, creds)
    first = dbauth.mint_database_credential()
    second = dbauth.mint_database_credential()
    assert first == second == "tok-1"
    assert creds.refreshes == 1  # the cache keeps the control-plane call off the hot path


def test_token_inside_the_safety_margin_is_not_reused(gcp_env):
    # Expires in 3 minutes, inside the 5-minute margin: every call must refresh.
    creds = FakeCreds(tokens=["tok-1", "tok-2"], expiries=[_in(180), _in(3600)])
    _use_creds(gcp_env, creds)
    assert dbauth.mint_database_credential() == "tok-1"
    assert dbauth.mint_database_credential() == "tok-2"
    assert creds.refreshes == 2


def test_naive_utc_expiry_is_read_as_utc():
    ttl = dbauth._gcp_credential_ttl(_in(7200))
    assert 6880 < ttl <= 6900  # two hours less the 5-minute margin, within a few seconds


def test_missing_expiry_falls_back_to_the_short_ttl():
    assert dbauth._gcp_credential_ttl(None) == dbauth._TOKEN_FALLBACK_TTL_SECS


# --------------------------------------------------------------------------- #
# Fail closed
# --------------------------------------------------------------------------- #


def test_no_application_default_credentials_fails_closed(gcp_env):
    def no_adc():
        raise RuntimeError("could not find Application Default Credentials")

    gcp_env.setattr(dbauth, "_gcp_credentials_source", no_adc)
    # A Lakebase mint or a password must never stand in for a missing GCP credential.
    gcp_env.setattr(dbauth, "mint_lakebase_token", lambda: pytest.fail("no cross-provider fallback"))
    with pytest.raises(RuntimeError, match="Application Default Credentials"):
        dbauth.mint_database_credential()


def test_refresh_that_yields_no_token_is_refused(gcp_env):
    creds = FakeCreds(tokens=[None], expiries=[_in(3600)])
    _use_creds(gcp_env, creds)
    with pytest.raises(RuntimeError, match="no access token"):
        dbauth.mint_database_credential()


def test_lakebase_mode_never_uses_the_gcp_source(gcp_env):
    gcp_env.setenv("PARTYLINE_DB_AUTH", "lakebase")
    gcp_env.setenv("ENDPOINT_NAME", "projects/p/branches/b/endpoints/e")
    gcp_env.setattr(dbauth, "_gcp_credentials_source", lambda: pytest.fail("gcp used in lakebase mode"))
    gcp_env.setattr(dbauth, "mint_lakebase_token", lambda: "lb-token")
    assert dbauth.mint_database_credential() == "lb-token"


def test_password_mode_has_no_oauth_credential(gcp_env):
    gcp_env.setenv("PARTYLINE_DB_AUTH", "password")
    gcp_env.setenv("PGPASSWORD", "x")
    with pytest.raises(RuntimeError, match="no OAuth credential provider"):
        dbauth.mint_database_credential()


# --------------------------------------------------------------------------- #
# Wiring
# --------------------------------------------------------------------------- #


def test_connection_and_listener_share_the_dispatcher():
    from app import db, notify

    assert db._mint_token is dbauth.mint_database_credential
    assert notify._mint_token is dbauth.mint_database_credential


def test_login_password_under_gcp_iam_is_the_minted_token(gcp_env):
    # The retention job reads its login password through login_password(); it must get the
    # GCP token under gcp-iam, not a Lakebase mint or a password.
    _use_creds(gcp_env, FakeCreds(tokens=["tok-login"], expiries=[_in(3600)]))
    gcp_env.setattr(dbauth, "mint_lakebase_token", lambda: pytest.fail("lakebase used under gcp-iam"))
    assert dbauth.login_password() == "tok-login"


# --------------------------------------------------------------------------- #
# The server must actually connect in this mode
# --------------------------------------------------------------------------- #


def test_static_password_is_refused_next_to_gcp_iam():
    with pytest.raises(ConfigInvalid, match="PGPASSWORD"):
        validate_postgres(dict(GCP_ENV, PGPASSWORD="static"), "gcp-iam")


def test_db_is_configured_without_a_lakebase_endpoint(gcp_env):
    # Regression: every non-password mode used to need ENDPOINT_NAME, so a gcp-iam server
    # waited for a Lakebase endpoint for ever and never opened its pool.
    assert Settings(pg_host=None, pg_user=None, endpoint_name=None).db_configured is True


def test_lakebase_still_needs_its_endpoint(gcp_env):
    gcp_env.setenv("PARTYLINE_DB_AUTH", "lakebase")
    assert Settings(pg_host=None, pg_user=None, endpoint_name=None).db_configured is False


_BOOT = """
import datetime, os
token = os.environ.pop("TEST_DB_TOKEN")
from app import dbauth
class Creds:
    token = None
    expiry = None
    def refresh(self, request):
        self.token = token
        self.expiry = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=1)
dbauth._gcp_credentials_source = lambda: Creds()
from fastapi.testclient import TestClient
from app.main import app
with TestClient(app) as client:
    assert client.get("/api/health").json()["db_configured"] is True
    response = client.get("/api/agents")
    assert response.status_code == 200, response.text
print("SERVED")
"""


def test_server_reaches_postgres_with_the_minted_token():
    import psycopg

    try:
        psycopg.connect(connect_timeout=3).close()  # PG* from tests/conftest.py
    except psycopg.OperationalError as exc:
        pytest.skip(f"no usable local Postgres (run: docker compose up -d): {exc}")
    # The minted token is the login password, so the test database's password stands in for it.
    env = {k: v for k, v in os.environ.items() if k not in RELEVANT_ENV}
    env.update(
        PARTYLINE_DB_AUTH="gcp-iam",
        PGHOST=os.environ["PGHOST"], PGPORT=os.environ["PGPORT"], PGUSER=os.environ["PGUSER"],
        PGDATABASE=os.environ["PGDATABASE"], PGSSLMODE=os.environ["PGSSLMODE"],
        PARTYLINE_OTEL_ENABLED="false", TEST_DB_TOKEN=os.environ["PGPASSWORD"],
        PYTHONPATH=str(pathlib.Path(__file__).parents[1] / "covasant-partyline"),
    )
    result = subprocess.run([sys.executable, "-c", _BOOT], env=env, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0 and "SERVED" in result.stdout, result.stderr[-2000:]
