"""Runtime configuration, sourced entirely from environment variables.

In a deployed Databricks App the Postgres (PG*) variables are auto-injected when a
Lakebase resource is bound to the app; ``ENDPOINT_NAME`` (the autoscale endpoint resource
name) is *not* auto-injected and is supplied by the bundle's app config.env.
Locally, populate these via a .env file (see .env.example).

Portability contract (ADR 2026-12-21-multi-host-portability, Decisions 3 and 6):

* ``PORT`` wins, then the Databricks compatibility fallback ``DATABRICKS_APP_PORT``, then 8000.
* ``PARTYLINE_DB_AUTH`` selects the database credential provider. Unset, it is inferred
  in a fixed order (see :func:`resolve_db_auth`). Modes that need a cloud SDK other than
  Lakebase land with their own issues; until then they are refused rather than guessed.
* The compiled-in Lakebase endpoint is a Databricks compatibility shim. It applies only
  when strong Databricks Apps runtime markers are present.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

# Compatibility shim: the historical production endpoint, used only under strong Databricks
# Apps markers when ENDPOINT_NAME is absent. Never applied to other hosts.
_LEGACY_LAKEBASE_ENDPOINT = "projects/partyline/branches/production/endpoints/primary"

# Modes this build can serve. The rest of the ADR table is recognised so the error names
# the issue that delivers it.
DB_AUTH_MODES = ("password", "lakebase", "gcp-iam")
_DB_AUTH_PENDING = {
    "azure-entra": "#120 (Azure target)",
    "aws-rds-iam": "#120 (AWS target)",
}
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_UNVERIFIED_SSLMODES = {"disable", "allow", "prefer"}
_PG_DEFAULT_DATABASE = "databricks_postgres"


class ConfigError(ValueError):
    """Base class for startup configuration problems."""


class ConfigMissing(ConfigError):
    """No database auth is selectable yet.

    A Databricks Lakebase binding can inject PG* variables after the process starts, so the
    server treats this as "wait and serve health/UI", not as a crash.
    """


class ConfigInvalid(ConfigError):
    """An explicit setting is wrong. Startup must fail; there is no silent fallback."""


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("true", "1", "yes")


def _nonblank(value: str | None) -> str | None:
    stripped = (value or "").strip()
    return stripped or None


def strong_databricks_runtime(env: Mapping[str, str]) -> bool:
    """True only when at least two app-specific Databricks markers are set.

    Generic workspace variables (DATABRICKS_HOST, DATABRICKS_WORKSPACE_ID) do not count:
    they exist in ordinary CLI environments, and one lookalike is not enough.
    """
    markers = ("DATABRICKS_APP_NAME", "DATABRICKS_APP_URL", "DATABRICKS_APP_PORT")
    return sum(1 for key in markers if _nonblank(env.get(key))) >= 2


def resolve_port(env: Mapping[str, str]) -> int:
    """PORT, else DATABRICKS_APP_PORT, else 8000. Blank counts as unset."""
    for key in ("PORT", "DATABRICKS_APP_PORT"):
        raw = _nonblank(env.get(key))
        if raw is None:
            continue
        try:
            port = int(raw)
        except ValueError:
            raise ConfigInvalid(f"{key} must be an integer 1-65535, got {raw!r}") from None
        if not 1 <= port <= 65535:
            raise ConfigInvalid(f"{key} must be an integer 1-65535, got {port}")
        return port
    return 8000


def resolve_db_auth(env: Mapping[str, str]) -> str:
    """Return the database credential provider, per ADR Decision 3.

    1. ``PARTYLINE_DB_AUTH`` set -> use it. Set-but-blank is an error, not inference.
    2. else ``ENDPOINT_NAME`` present, or strong Databricks markers -> ``lakebase``.
    3. else ``PARTYLINE_LOCAL=true`` or ``PGPASSWORD`` present -> ``password``.
    4. else :class:`ConfigMissing`.
    """
    raw = env.get("PARTYLINE_DB_AUTH")
    if raw is not None:
        mode = raw.strip()
        if not mode:
            raise ConfigInvalid(
                "PARTYLINE_DB_AUTH is set but blank; set one of "
                f"{', '.join(DB_AUTH_MODES)} or unset it"
            )
        if mode in DB_AUTH_MODES:
            return mode
        if mode in _DB_AUTH_PENDING:
            raise ConfigInvalid(
                f"PARTYLINE_DB_AUTH={mode} is defined by the ADR but lands with "
                f"{_DB_AUTH_PENDING[mode]}; this build serves {', '.join(DB_AUTH_MODES)}"
            )
        raise ConfigInvalid(
            f"unknown PARTYLINE_DB_AUTH={mode!r}; expected one of {', '.join(DB_AUTH_MODES)}"
        )
    if _nonblank(env.get("ENDPOINT_NAME")) or strong_databricks_runtime(env):
        return "lakebase"
    if _truthy(env.get("PARTYLINE_LOCAL")) or _nonblank(env.get("PGPASSWORD")):
        return "password"
    raise ConfigMissing(
        "no database auth selected: set PARTYLINE_DB_AUTH, ENDPOINT_NAME (Lakebase), "
        "or PGPASSWORD / PARTYLINE_LOCAL=true (password)"
    )


def resolve_endpoint_name(env: Mapping[str, str]) -> str | None:
    """ENDPOINT_NAME, or the legacy compiled endpoint under strong Databricks markers."""
    explicit = _nonblank(env.get("ENDPOINT_NAME"))
    if explicit:
        return explicit
    return _LEGACY_LAKEBASE_ENDPOINT if strong_databricks_runtime(env) else None


def validate_postgres(env: Mapping[str, str], mode: str) -> None:
    """Check the PG* contract for an already-resolved mode. Raises :class:`ConfigInvalid`."""
    pg_port_raw = _nonblank(env.get("PGPORT")) or "5432"
    try:
        pg_port = int(pg_port_raw)
    except ValueError:
        raise ConfigInvalid(f"PGPORT must be an integer 1-65535, got {pg_port_raw!r}") from None
    if not 1 <= pg_port <= 65535:
        raise ConfigInvalid(f"PGPORT must be an integer 1-65535, got {pg_port}")
    if pg_port == 6432:
        raise ConfigInvalid(
            "PGPORT=6432 is PgBouncer's transaction pooler, which breaks LISTEN/NOTIFY and "
            "session SET; connect to 5432"
        )

    pg_host = _nonblank(env.get("PGHOST"))
    sslmode = (_nonblank(env.get("PGSSLMODE")) or "require").lower()
    if (
        sslmode in _UNVERIFIED_SSLMODES
        and pg_host
        and pg_host not in _LOOPBACK_HOSTS
        and not _truthy(env.get("PARTYLINE_DB_ALLOW_INSECURE_NONLOOPBACK"))
    ):
        raise ConfigInvalid(
            f"PGSSLMODE={sslmode} to non-loopback host {pg_host!r} sends credentials in "
            "cleartext or unverified; use require or stronger, or set "
            "PARTYLINE_DB_ALLOW_INSECURE_NONLOOPBACK=true for a controlled private network"
        )

    if mode == "password":
        missing = [
            name
            for name in ("PGHOST", "PGUSER", "PGDATABASE", "PGPASSWORD")
            if not _nonblank(env.get(name))
        ]
        if missing:
            raise ConfigInvalid(
                "PARTYLINE_DB_AUTH=password requires " + ", ".join(missing)
            )
    if mode == "gcp-iam":
        # No database password: the login token is minted at connect time. PGUSER must be
        # the Cloud SQL IAM database user for the runtime service account.
        missing = [
            name
            for name in ("PGHOST", "PGUSER", "PGDATABASE")
            if not _nonblank(env.get(name))
        ]
        if missing:
            raise ConfigInvalid(
                "PARTYLINE_DB_AUTH=gcp-iam requires " + ", ".join(missing)
                + " (PGUSER is the Cloud SQL IAM database user, not a password)"
            )
        if _nonblank(env.get("PGPASSWORD")):
            # ADR Decision 3: a static password next to an IAM mode is a contradiction.
            raise ConfigInvalid(
                "PARTYLINE_DB_AUTH=gcp-iam must not be combined with PGPASSWORD; the login "
                "token is minted at connect time"
            )


def validate_startup(env: Mapping[str, str] | None = None) -> str:
    """Resolve and check everything the server needs before it opens a socket.

    Returns the database mode. Raises :class:`ConfigMissing` when no DB auth is selected,
    and :class:`ConfigInvalid` when an explicit setting is wrong.
    """
    env = os.environ if env is None else env
    resolve_port(env)
    mode = resolve_db_auth(env)
    validate_postgres(env, mode)
    return mode


@dataclass(frozen=True)
class Settings:
    # --- HTTP server ---
    # PORT, then the Databricks fallback DATABRICKS_APP_PORT, then 8000 (see resolve_port).
    port: int = resolve_port(os.environ)
    host: str = os.getenv("APP_HOST", "0.0.0.0")

    # --- Lakebase / Postgres (autoscale) ---
    pg_host: str | None = os.getenv("PGHOST")
    pg_database: str = os.getenv("PGDATABASE", _PG_DEFAULT_DATABASE)
    pg_user: str | None = os.getenv("PGUSER")
    pg_port: str = os.getenv("PGPORT", "5432")
    pg_sslmode: str = os.getenv("PGSSLMODE", "require")
    # Full Lakebase endpoint resource name, e.g.
    #   projects/<project-id>/branches/<branch-id>/endpoints/<endpoint-id>
    # Used to mint short-lived OAuth database credentials and to self-provision the
    # project/branch/endpoint if missing (see app/db.py). Normally supplied by app.yaml env
    # (re-read on every start). Under strong Databricks markers, a missing variable falls
    # back to the compiled endpoint, so db_configured stays true and the DB layer still
    # comes up instead of 500'ing every route with PoolClosed.
    endpoint_name: str | None = resolve_endpoint_name(os.environ)

    # --- Behaviour ---
    # Whether to run CREATE TABLE IF NOT EXISTS migrations on startup (FR9).
    auto_migrate: bool = os.getenv("PARTYLINE_AUTO_MIGRATE", "true").lower() == "true"
    # Default TTL (seconds) for a resource claim when the caller doesn't specify one.
    default_claim_ttl_seconds: int = int(os.getenv("PARTYLINE_CLAIM_TTL", "900"))
    # A session's territory outlives a single task, so workdir claims get their own,
    # longer TTL. Refreshed on every heartbeat, so a live session holds indefinitely and
    # a dead one releases one TTL later without a session-end hook.
    workdir_claim_ttl_seconds: int = int(os.getenv("PARTYLINE_WORKDIR_TTL", "3600"))
    # Presence thresholds (see presence.py). Liveness DECAYS — it never removes a row.
    # An agent within live_seconds is 'live', within idle_seconds is 'idle', beyond that
    # 'stale'. Identity and read cursors survive all three: a returning agent must never
    # re-read its whole backlog.
    # Work-queue ownership fencing: when true, only a progress task's owner may update it (others
    # get a 409 naming the owner) until it is handed off. Off by default: several agents share some
    # folders today and would be refused.
    progress_fencing: bool = os.getenv("PARTYLINE_PROGRESS_FENCING", "").lower() in ("true", "1", "yes")
    presence_live_seconds: int = int(os.getenv("PARTYLINE_PRESENCE_LIVE", "300"))
    # Agents remain active for a day by default so a workday's roster is useful even
    # when an agent has not made a call recently. The DAB variable
    # `presence_idle_seconds` can override this per deployment.
    presence_idle_seconds: int = int(os.getenv("PARTYLINE_PRESENCE_IDLE", "86400"))
    # Refuse a post addressed to an agent_id that has never registered. On by default: an
    # unknown recipient is a typo, and a typo'd handoff is silently undeliverable forever.
    # Callers with a genuine pre-registration handoff pass allow_unregistered_recipient.
    strict_recipients: bool = os.getenv("PARTYLINE_STRICT_RECIPIENTS", "true").lower() == "true"

    @property
    def db_auth(self) -> str:
        """Resolved credential provider, re-read from the live environment.

        Raises :class:`ConfigError` when nothing is selectable or the selection is invalid.
        """
        return resolve_db_auth(os.environ)

    @property
    def local(self) -> bool:
        """True when the password provider is in use (local development, docker compose).

        Before #116 this meant ``PARTYLINE_LOCAL=true``. It now follows the resolved mode, so
        ``PGPASSWORD`` alone also selects password auth.
        """
        try:
            return self.db_auth == "password"
        except ConfigError:
            return False

    @property
    def db_configured(self) -> bool:
        # Re-read from the live environment on every check — Databricks Apps may
        # inject PGHOST/PGUSER *after* the process starts (resource binding race).
        try:
            mode = self.db_auth
        except ConfigError:
            return False
        pg_host = self.pg_host or os.getenv("PGHOST")
        pg_user = self.pg_user or os.getenv("PGUSER")
        if mode != "lakebase":
            return bool(pg_host and pg_user)
        # Only Lakebase mints its credential against an endpoint resource.
        endpoint = self.endpoint_name or os.getenv("ENDPOINT_NAME")
        return bool(pg_host and pg_user and endpoint)


settings = Settings()
