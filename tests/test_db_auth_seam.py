"""Container and database-credential seam (#116, ADR 2026-12-21 Decisions 3 and 6).

Resolution is tested with explicit env maps, so the result does not depend on the test
session's environment. The Settings checks use monkeypatch to control the live env.
Unit tests only: no database is needed.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from app import config
from app.config import (
    ConfigInvalid,
    ConfigMissing,
    resolve_db_auth,
    resolve_endpoint_name,
    resolve_port,
    strong_databricks_runtime,
    validate_postgres,
    validate_startup,
)

APP_DIR = Path(__file__).resolve().parents[1] / "covasant-partyline"
LOCAL_PG = {"PGHOST": "localhost", "PGUSER": "partyline", "PGDATABASE": "partyline", "PGPASSWORD": "partyline"}


# --------------------------------------------------------------------------- #
# PORT precedence
# --------------------------------------------------------------------------- #


def test_port_prefers_port_over_databricks_fallback():
    assert resolve_port({"PORT": "9000", "DATABRICKS_APP_PORT": "8123"}) == 9000


def test_port_falls_back_to_databricks_app_port():
    assert resolve_port({"DATABRICKS_APP_PORT": "8123"}) == 8123


def test_port_defaults_to_8000_and_treats_blank_as_unset():
    assert resolve_port({}) == 8000
    assert resolve_port({"PORT": "   ", "DATABRICKS_APP_PORT": "8123"}) == 8123


@pytest.mark.parametrize("bad", ["abc", "0", "65536", "-1", "80.5"])
def test_port_rejects_malformed_or_out_of_range(bad):
    with pytest.raises(ConfigInvalid):
        resolve_port({"PORT": bad})


# --------------------------------------------------------------------------- #
# PARTYLINE_DB_AUTH resolution order
# --------------------------------------------------------------------------- #


def test_password_inferred_from_pgpassword_alone():
    assert resolve_db_auth({"PGPASSWORD": "x"}) == "password"


def test_password_inferred_from_partyline_local():
    assert resolve_db_auth({"PARTYLINE_LOCAL": "true"}) == "password"


def test_endpoint_name_selects_lakebase_even_with_pgpassword_present():
    env = {"ENDPOINT_NAME": "projects/p/branches/b/endpoints/e", "PGPASSWORD": "x"}
    assert resolve_db_auth(env) == "lakebase"


def test_explicit_mode_overrides_inference():
    env = {"PARTYLINE_DB_AUTH": "password", "ENDPOINT_NAME": "projects/p/branches/b/endpoints/e"}
    assert resolve_db_auth(env) == "password"


def test_explicit_lakebase_mode_accepted():
    assert resolve_db_auth({"PARTYLINE_DB_AUTH": " lakebase "}) == "lakebase"


def test_nothing_selected_is_missing_not_guessed():
    with pytest.raises(ConfigMissing):
        resolve_db_auth({})


@pytest.mark.parametrize("pending,issue", [
    ("gcp-iam", "#119"),
    ("azure-entra", "#120"),
    ("aws-rds-iam", "#120"),
])
def test_pending_modes_are_refused_with_the_owning_issue(pending, issue):
    with pytest.raises(ConfigInvalid, match=issue):
        resolve_db_auth({"PARTYLINE_DB_AUTH": pending})


def test_unknown_mode_is_refused():
    with pytest.raises(ConfigInvalid, match="unknown"):
        resolve_db_auth({"PARTYLINE_DB_AUTH": "oracle"})


def test_blank_mode_is_an_error_even_when_endpoint_is_set():
    # Set-but-blank is an explicit (broken) choice; it must not fall through to inference.
    env = {"PARTYLINE_DB_AUTH": "   ", "ENDPOINT_NAME": "projects/p/branches/b/endpoints/e"}
    with pytest.raises(ConfigInvalid, match="blank"):
        resolve_db_auth(env)


# --------------------------------------------------------------------------- #
# Databricks compatibility shim
# --------------------------------------------------------------------------- #


def test_two_strong_markers_select_lakebase_with_legacy_endpoint():
    env = {"DATABRICKS_APP_NAME": "partyline", "DATABRICKS_APP_PORT": "8000"}
    assert strong_databricks_runtime(env)
    assert resolve_db_auth(env) == "lakebase"
    assert resolve_endpoint_name(env) == "projects/partyline/branches/production/endpoints/primary"


def test_a_single_lookalike_marker_is_not_databricks():
    env = {"DATABRICKS_APP_PORT": "8000", "DATABRICKS_HOST": "https://x", "DATABRICKS_WORKSPACE_ID": "1"}
    assert not strong_databricks_runtime(env)
    with pytest.raises(ConfigMissing):
        resolve_db_auth(env)
    assert resolve_endpoint_name(env) is None


def test_legacy_endpoint_never_applies_outside_databricks():
    assert resolve_endpoint_name({"PGPASSWORD": "x"}) is None


# --------------------------------------------------------------------------- #
# PG* contract
# --------------------------------------------------------------------------- #


def test_password_mode_with_complete_settings_validates():
    validate_postgres({**LOCAL_PG, "PGSSLMODE": "prefer"}, "password")


def test_password_mode_requires_pgpassword_and_database():
    env = {k: v for k, v in LOCAL_PG.items() if k != "PGPASSWORD"}
    with pytest.raises(ConfigInvalid, match="PGPASSWORD"):
        validate_postgres(env, "password")
    env = {k: v for k, v in LOCAL_PG.items() if k != "PGDATABASE"}
    with pytest.raises(ConfigInvalid, match="PGDATABASE"):
        validate_postgres(env, "password")


def test_pgport_6432_is_refused_as_pgbouncer():
    with pytest.raises(ConfigInvalid, match="6432"):
        validate_postgres({"PGPORT": "6432"}, "lakebase")


def test_pgport_out_of_range_refused():
    with pytest.raises(ConfigInvalid):
        validate_postgres({"PGPORT": "0"}, "lakebase")


def test_unverified_sslmode_to_remote_host_is_refused():
    env = {"PGHOST": "db.example.internal", "PGSSLMODE": "prefer"}
    with pytest.raises(ConfigInvalid, match="cleartext"):
        validate_postgres(env, "lakebase")


def test_unverified_sslmode_allowed_on_loopback_and_with_explicit_opt_in():
    validate_postgres({"PGHOST": "127.0.0.1", "PGSSLMODE": "disable"}, "lakebase")
    env = {"PGHOST": "10.0.0.5", "PGSSLMODE": "prefer", "PARTYLINE_DB_ALLOW_INSECURE_NONLOOPBACK": "true"}
    validate_postgres(env, "lakebase")


def test_require_to_remote_host_is_the_floor_and_passes():
    validate_postgres({"PGHOST": "db.example.internal", "PGSSLMODE": "require"}, "lakebase")


def test_validate_startup_returns_mode_for_local_env():
    assert validate_startup({**LOCAL_PG, "PORT": "8000"}) == "password"


def test_validate_startup_surfaces_missing_selection():
    with pytest.raises(ConfigMissing):
        validate_startup({})


# --------------------------------------------------------------------------- #
# Live Settings properties (read the process environment)
# --------------------------------------------------------------------------- #


@pytest.fixture()
def clean_env(monkeypatch):
    # conftest sets PARTYLINE_LOCAL and PGPASSWORD for the whole session; clear them so the
    # fixture starts from "nothing selected".
    for key in ("PARTYLINE_DB_AUTH", "ENDPOINT_NAME", "DATABRICKS_APP_NAME",
                "DATABRICKS_APP_URL", "DATABRICKS_APP_PORT", "PARTYLINE_LOCAL", "PGPASSWORD"):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def test_settings_local_follows_resolved_password_mode(clean_env):
    clean_env.setenv("PGPASSWORD", "x")
    assert config.settings.local is True
    assert config.settings.db_auth == "password"


def test_settings_db_configured_is_false_not_raising_when_unselected(clean_env):
    assert config.settings.db_configured is False
    assert config.settings.local is False


def test_settings_invalid_selection_reads_as_unconfigured(clean_env):
    clean_env.setenv("PARTYLINE_DB_AUTH", "gcp-iam")
    assert config.settings.db_configured is False
    with pytest.raises(ConfigInvalid):
        _ = config.settings.db_auth


# --------------------------------------------------------------------------- #
# Boot without the Databricks SDK in password mode
# --------------------------------------------------------------------------- #


def test_password_mode_imports_without_databricks_sdk():
    code = (
        "import sys; import app.dbauth, app.config; "
        "assert 'databricks' not in sys.modules, 'databricks SDK imported eagerly'; "
        "print('ok')"
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(APP_DIR),
        "PARTYLINE_DB_AUTH": "password",
        "PGPASSWORD": "partyline",
        "PGHOST": "localhost",
        "PGUSER": "partyline",
        "PGDATABASE": "partyline",
    }
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


_STARTUP_PROBE = """
import sys
from fastapi.testclient import TestClient
from app.main import app
with TestClient(app) as client:
    status = client.get("/api/health").status_code
print("health", status)
"""


def _startup(env_overrides: dict) -> subprocess.CompletedProcess:
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(APP_DIR), "PORT": "18765"}
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-c", _STARTUP_PROBE], env=env, capture_output=True, text=True, timeout=120
    )


def test_nothing_selected_serves_health_instead_of_crashing():
    # The Databricks binding race: no DB env yet must not stop the server from answering.
    result = _startup({})
    assert result.returncode == 0, result.stderr[-2000:]
    assert "health 200" in result.stdout


def test_invalid_explicit_selection_refuses_to_start():
    # Explicit but wrong settings fail closed; there is no silent fallback.
    result = _startup({"PARTYLINE_DB_AUTH": "gcp-iam"})
    assert result.returncode != 0
    assert "gcp-iam" in result.stderr and "#119" in result.stderr


def test_login_password_in_password_mode_returns_pgpassword(clean_env):
    from app import dbauth

    clean_env.setenv("PARTYLINE_DB_AUTH", "password")
    clean_env.setenv("PGPASSWORD", "from-env")
    assert dbauth.login_password() == "from-env"
