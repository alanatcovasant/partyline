"""Lakebase (autoscale Postgres) access: OAuth-authenticated connection pool, idempotent
schema bootstrap (PRD §10), and the data-access layer for the bus.

Auth follows the canonical Lakebase Autoscaling pattern: a psycopg ``ConnectionPool`` whose
connection class mints a fresh, short-lived OAuth database credential each time a physical
connection is opened. ``max_lifetime`` recycles connections before the ~1h token expiry, so
no background refresh thread is needed.

The connection uses the *app service principal* identity (``PGUSER``). Per-request OBO
(the calling user's identity) is captured separately at the HTTP layer for audit — see
auth.py — and stamped into ``messages.author``.
"""

from __future__ import annotations

import contextlib
import contextvars
import difflib
import json
import logging
import os
import re
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import presence
from .config import settings
from .dbauth import app_version, mint_database_credential

log = logging.getLogger("partyline.db")

NOTIFY_CHANNEL = "partyline"

# The app's service principal has CREATE on the database (CAN_CONNECT_AND_CREATE) but not
# on the pre-owned `public` schema (Postgres 15+ default). So the bus owns its own schema;
# every connection sets search_path to it, and init_schema creates it first.
APP_SCHEMA = "partyline"

# --------------------------------------------------------------------------- #
# Cost attribution (consumption tagging)
# --------------------------------------------------------------------------- #
# Every Lakebase connection the app opens carries application_name=partyline —
# visible in pg_stat_activity and Lakebase monitoring, it's what lets a DBU/CU
# spike be attributed back to this service. Request-scoped work refines it to
# partyline.<activity> (messaging, validation, triage, ...) via the contextvar
# below: the HTTP middleware in main.py maps the route to an activity, and the
# pool stamps it onto every checked-out connection. Internal callers (the LISTEN
# fan-out, the migrate script, the retention job) set their own fixed names.

_activity: contextvars.ContextVar[str] = contextvars.ContextVar("partyline_activity", default="")


def set_activity(name: str) -> contextvars.Token:
    """Scope the Lakebase application_name to ``partyline.<name>`` for this task."""
    return _activity.set(name)


def reset_activity(token: contextvars.Token) -> None:
    _activity.reset(token)


def application_name() -> str:
    """``partyline`` or ``partyline.<activity>`` when a request middleware scoped one."""
    act = _activity.get()
    return f"partyline.{act}" if act else "partyline"


class _ActivityPool(ConnectionPool):
    """ConnectionPool that re-stamps ``application_name`` on every checkout.

    application_name is a session GUC that survives COMMIT, so a request-scoped
    sub-tag would linger on a pooled connection and mislabel the next borrower —
    re-stamp per checkout instead of per-connect.
    """

    @contextlib.contextmanager
    def connection(self, *args, **kwargs):
        with super().connection(*args, **kwargs) as conn:
            conn.execute("SELECT set_config('application_name', %s, false)", (application_name(),))
            yield conn


_pool: ConnectionPool | None = None
_pool_opened = False
_mint_token = mint_database_credential  # login credential for the resolved provider (app/dbauth.py)
_app_version = app_version


def _conninfo() -> str:
    # Re-read from env at call time — Databricks Apps may inject PG* variables after
    # the process starts (resource binding race), so the frozen Settings fields can be
    # None even though the env vars are available by the time open_pool() runs.
    import os

    pg_host = settings.pg_host or os.getenv("PGHOST", "")
    pg_user = settings.pg_user or os.getenv("PGUSER", "")
    pg_database = settings.pg_database or os.getenv("PGDATABASE", "databricks_postgres")
    pg_port = settings.pg_port or os.getenv("PGPORT", "5432")
    pg_sslmode = settings.pg_sslmode or os.getenv("PGSSLMODE", "require")
    # connect_timeout bounds a stalled TCP/TLS handshake (Lakebase scaling from zero,
    # control-plane slowness). TCP keepalives let the kernel surface a silently-dropped
    # socket as an error instead of a pooled connection that hangs on first use.
    return (
        f"dbname={pg_database} user={pg_user} host={pg_host} port={pg_port} "
        f"sslmode={pg_sslmode} connect_timeout=10 application_name=partyline "
        "keepalives=1 keepalives_idle=30 keepalives_interval=10 keepalives_count=3"
    )


class OAuthConnection(psycopg.Connection):
    """psycopg connection that injects a fresh Lakebase token as the password."""

    @classmethod
    def connect(cls, conninfo: str = "", **kwargs):  # type: ignore[override]
        kwargs["password"] = _mint_token()
        return super().connect(conninfo, **kwargs)


def get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        kwargs: dict = {
            "conninfo": _conninfo(),
            "min_size": 1,
            "max_size": 10,
            "open": False,
            # search_path pins all statements to the app's own schema (see APP_SCHEMA).
            # statement_timeout caps any single query so a hung statement (lock wait,
            # Lakebase stall) can't pin a threadpool thread forever and starve the server.
            "kwargs": {
                "row_factory": dict_row,
                "options": f"-c search_path={APP_SCHEMA} -c statement_timeout=30000",
            },
        }
        if settings.local:
            # Local dev: use PGPASSWORD, standard connection class, no token rotation.
            import os

            kwargs["kwargs"]["password"] = os.environ.get("PGPASSWORD", "")
        else:
            # Deployed: OAuth token rotation via Lakebase credential minting.
            kwargs["connection_class"] = OAuthConnection
            kwargs["max_lifetime"] = 2700  # 45m: recycle before the ~1h token expiry
        _pool = _ActivityPool(**kwargs)
    # Self-heal: open the pool on first use if startup never did (e.g. PG* env injected
    # after the startup window — otherwise the pool stays constructed-but-closed and every
    # query fails forever until a manual restart). open() is idempotent on an already-open
    # pool; guard on db_configured so we don't burn connect_timeout against an empty host.
    global _pool_opened
    if not _pool_opened and settings.db_configured:
        try:
            _pool.open(wait=True, timeout=30.0)
            _pool_opened = True
            log.info("Connection pool opened")
        except Exception:
            # A pool that failed to open is closed, and psycopg cannot reopen a closed
            # pool. Discard it so the next call builds a fresh one (self-heal), and
            # re-raise — never return a dead pool that would then raise PoolClosed on use
            # (which is exactly what crashed startup once mint began failing).
            log.exception("Pool open failed; discarding pool for rebuild")
            try:
                _pool.close()
            except Exception:
                pass
            _pool = None
            _pool_opened = False
            raise
    return _pool


def open_pool() -> None:
    log.info("Opening connection pool (host=%s db=%s) ...", settings.pg_host, settings.pg_database)
    get_pool()  # constructs and opens (idempotent; see self-heal note in get_pool)
    log.info("Connection pool open")


def close_pool() -> None:
    global _pool, _pool_opened
    log.info("Closing connection pool")
    if _pool is not None:
        _pool.close()
    # Reset so a subsequent get_pool() builds a fresh pool — a psycopg pool cannot be
    # reopened once closed.
    _pool = None
    _pool_opened = False
    log.info("Connection pool closed")


# --------------------------------------------------------------------------- #
# Schema (FR9: idempotent self-provisioning) — mirrors PRD §10
# --------------------------------------------------------------------------- #

_SCHEMA = """
CREATE SCHEMA IF NOT EXISTS partyline;

CREATE TABLE IF NOT EXISTS progress_tasks (
    id UUID PRIMARY KEY,
    folder TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued','active','blocked','done','cancelled')),
    agent_id TEXT NOT NULL,
    summary TEXT NOT NULL,
    details TEXT,
    workstream TEXT,
    workdir TEXT,
    branch TEXT,
    issue_ref TEXT,
    next_action TEXT,
    handoff_to TEXT,
    handoff_from TEXT,
    handoff_note TEXT,
    handoff_offered_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS progress_one_current_folder
    ON progress_tasks(folder) WHERE status IN ('active','blocked');
CREATE INDEX IF NOT EXISTS progress_folder ON progress_tasks(folder, created_at DESC);
CREATE TABLE IF NOT EXISTS progress_updates (
    id BIGSERIAL PRIMARY KEY,
    operation_id UUID UNIQUE NOT NULL,
    task_id UUID NOT NULL REFERENCES progress_tasks(id) ON DELETE CASCADE,
    folder TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL,
    details TEXT,
    author TEXT,
    request JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS progress_task_history ON progress_updates(task_id, id DESC);

CREATE TABLE IF NOT EXISTS vq_items (
    id UUID PRIMARY KEY,
    issue_ref TEXT NOT NULL,
    target TEXT NOT NULL,
    script TEXT,
    proc TEXT,
    pr TEXT,
    enqueued_by TEXT NOT NULL,
    claimed_by TEXT,
    claimed_until TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (issue_ref, target)
);
CREATE TABLE IF NOT EXISTS vq_runs (
    id BIGSERIAL PRIMARY KEY,
    operation_id UUID UNIQUE NOT NULL,
    item_id UUID NOT NULL REFERENCES vq_items(id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    exit_code INT NOT NULL CHECK (exit_code IN (0,1,2)),
    executed BOOLEAN NOT NULL DEFAULT false,
    commit TEXT,
    output_tail TEXT,
    request JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS vq_runs_item ON vq_runs(item_id, id DESC);
CREATE TABLE IF NOT EXISTS vq_dispositions (
    id BIGSERIAL PRIMARY KEY,
    operation_id UUID UNIQUE NOT NULL,
    item_id UUID NOT NULL REFERENCES vq_items(id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    evidence_url TEXT NOT NULL,
    last_run_id BIGINT,
    request JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS vq_dispositions_item ON vq_dispositions(item_id, id DESC);

-- Work queue: a read-through MIRROR of GitHub issues (GitHub stays the source). A claim is a live row in
-- claims keyed issue:owner/repo#N, never a column here. Keep comments semicolon-free: _SCHEMA is split on it.
CREATE TABLE IF NOT EXISTS work_items (
    source_ref     TEXT PRIMARY KEY,
    repo           TEXT NOT NULL,
    number         INT NOT NULL,
    title          TEXT NOT NULL,
    url            TEXT,
    gh_state       TEXT NOT NULL DEFAULT 'open',
    labels         JSONB NOT NULL DEFAULT '[]',
    assignees      JSONB NOT NULL DEFAULT '[]',
    priority       TEXT,
    severity       TEXT,
    points         INT,
    cluster        TEXT,
    band           INT,
    claim_label    BOOLEAN NOT NULL DEFAULT false,
    external_claim TEXT,
    operator       TEXT,
    excluded_by    TEXT,
    gh_created_at  TIMESTAMPTZ,
    gh_updated_at  TIMESTAMPTZ,
    first_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    synced_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS work_items_queue ON work_items(repo, gh_state, band, points, gh_created_at);
CREATE INDEX IF NOT EXISTS work_items_ref_lower ON work_items(lower(source_ref));

CREATE TABLE IF NOT EXISTS agents (
    agent_id       TEXT PRIMARY KEY,
    owner          TEXT NOT NULL,
    repo           TEXT NOT NULL,
    branch         TEXT,
    display_name   TEXT,
    owner_email    TEXT,
    owner_display_name TEXT,
    owner_aliases  JSONB NOT NULL DEFAULT '[]'::jsonb,
    -- Optional client fingerprint (harness + model). Nullable: not every runtime can
    -- report them. Keep this comment semicolon-free: _SCHEMA is split on the semicolon.
    harness        TEXT,
    model          TEXT,
    registered_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_heartbeat TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- Operational capacity declared by the agent, distinct from heartbeat presence.
    -- Null means undeclared, never a fabricated available or busy state.
    work_status TEXT,
    work_status_note TEXT,
    work_status_issue_ref TEXT,
    work_status_updated_at TIMESTAMPTZ,
    retired_at TIMESTAMPTZ,
    retired_reason TEXT,
    retired_by TEXT,
    blocked_at TIMESTAMPTZ,
    blocked_reason TEXT,
    blocked_by TEXT
);

CREATE TABLE IF NOT EXISTS owner_aliases (
    alias          TEXT PRIMARY KEY,
    owner          TEXT NOT NULL,
    source_agent_id TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS messages (
    id            BIGSERIAL PRIMARY KEY,
    agent_id      TEXT        NOT NULL,
    author        TEXT,
    message_type  TEXT        NOT NULL,
    recipient     TEXT,
    repo          TEXT,
    branch        TEXT,
    resource_path TEXT,
    issue_ref     TEXT,
    -- summary: a concise, agent-authored one-liner (the "what") — payload holds the full
    -- detail (the "why/how"). Readers get summary by default and fetch payload on demand,
    -- so the common case costs a fraction of the tokens. Null summary means fall back to
    -- payload. (Keep this comment free of semicolons: _SCHEMA is split on the semicolon.)
    summary       TEXT,
    payload       TEXT,
    metadata      JSONB       NOT NULL DEFAULT '{}'::jsonb,
    mentions      TEXT[]      NOT NULL DEFAULT '{}',
    reply_to_id   BIGINT      REFERENCES messages(id),
    conversation_id UUID,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- event_time: when the agent EMITTED the event (set by the bridge at enqueue) —
    --   the truthful "when did this happen", since a queued/retried/reposted send may
    --   insert much later. received_at: when the APP accepted the POST. Both nullable so
    --   existing rows and non-bridge callers keep working — post_message defaults
    --   event_time to now(). (Keep this comment semicolon-free: _SCHEMA is split on the
    --   semicolon.)
    event_time    TIMESTAMPTZ,
    received_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_messages_issue_ref ON messages (issue_ref);
-- Serves the "latest status per agent" lateral join in list_agents (dashboard/extension
-- agent grid): newest status row per agent_id without scanning the whole table.
CREATE INDEX IF NOT EXISTS idx_messages_agent_status ON messages (agent_id, message_type, created_at DESC);

-- Retention archive: the retention job moves (not deletes) old messages here, in the
-- same transaction as the prune, so history survives OLTP pruning. Queryable from
-- Unity Catalog via the registered `partyline_pg` catalog. No FK: archived rows keep
-- their original reply_to_id values even when the referenced row is archived too.
-- (Interim for PRD §7.10 until the Lakehouse Sync API is available programmatically.)
CREATE TABLE IF NOT EXISTS messages_archive (LIKE messages INCLUDING ALL);

-- Tracked questions (#136). id is the question message's id, but there is deliberately no foreign key:
-- messages are archived out of the live table and a question must survive that. See app/questions.py.
CREATE TABLE IF NOT EXISTS questions (
    id                BIGINT      PRIMARY KEY,
    asker             TEXT        NOT NULL,
    author            TEXT,
    waiting_on        TEXT,
    mentions          TEXT[]      NOT NULL DEFAULT '{}',
    repo              TEXT,
    branch            TEXT,
    issue_ref         TEXT,
    question          TEXT        NOT NULL,
    detail            TEXT,
    recommendation    TEXT,
    justification     TEXT,
    conversation_id   UUID,
    state             TEXT        NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'answered', 'withdrawn')),
    answer            TEXT,
    closed_by         TEXT,
    closed_at         TIMESTAMPTZ,
    answer_message_id BIGINT,
    withdraw_reason   TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_questions_state ON questions (state, id);
CREATE INDEX IF NOT EXISTS idx_questions_waiting_on ON questions (waiting_on, state);

-- Seats with a role, and the proof they give (#140, #142): can_decide may answer a question marked needs_decision,
-- is_admin may manage roles. key_hash is a SHA-256 of the key, never the key, and empty for a seat without one.
-- See app/deciders.py and app/roles.py.
CREATE TABLE IF NOT EXISTS decision_makers (
    agent_id   TEXT        PRIMARY KEY,
    key_hash   TEXT        NOT NULL,
    granted_by TEXT        NOT NULL,
    granted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    can_decide BOOLEAN     NOT NULL DEFAULT true,
    is_admin   BOOLEAN     NOT NULL DEFAULT false
);

-- Requests for a role change, and the log of every change (#142). See app/roles.py.
CREATE TABLE IF NOT EXISTS role_changes (
    id           BIGSERIAL   PRIMARY KEY,
    action       TEXT        NOT NULL,
    role         TEXT,
    seat         TEXT        NOT NULL,
    key_hash     TEXT,
    reason       TEXT,
    requested_by TEXT        NOT NULL,
    requested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    state        TEXT        NOT NULL CHECK (state IN ('open', 'approved', 'denied', 'replaced')),
    decided_by   TEXT,
    decided_at   TIMESTAMPTZ,
    github_login TEXT,
    detail       TEXT
);

-- Whose GitHub account a login is (#155), so an issue's assignee sees the questions about it. Only an admin links
-- one, and it gives no role. Logins are stored in lower case. See app/roles.py.
CREATE TABLE IF NOT EXISTS github_logins (
    login     TEXT        PRIMARY KEY,
    person    TEXT        NOT NULL,
    linked_by TEXT        NOT NULL,
    linked_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Personal settings and private contact details (#144). Never exposed in agent lists or logs.
CREATE TABLE IF NOT EXISTS user_profiles (
    agent_id          TEXT PRIMARY KEY,
    theme             TEXT NOT NULL DEFAULT 'system' CHECK (theme IN ('light', 'dark', 'system')),
    email             TEXT,
    teams             TEXT,
    mobile            TEXT,
    timezone          TEXT,
    quiet_hours_start TEXT,
    quiet_hours_end   TEXT,
    preferred_channel TEXT CHECK (preferred_channel IS NULL OR preferred_channel IN ('dashboard', 'email', 'teams', 'mobile')),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Scoped, expiring approvals that scripts can check atomically (#147).
CREATE TABLE IF NOT EXISTS approvals (
    id              BIGSERIAL   PRIMARY KEY,
    requester       TEXT        NOT NULL,
    action          TEXT        NOT NULL,
    target          TEXT        NOT NULL,
    commit_sha      TEXT,
    reason          TEXT,
    state           TEXT        NOT NULL CHECK (state IN ('open', 'approved', 'denied', 'withdrawn', 'used')),
    ttl_seconds     INTEGER     NOT NULL DEFAULT 14400,
    decided_by      TEXT,
    decided_at      TIMESTAMPTZ,
    decision_reason TEXT,
    expires_at      TIMESTAMPTZ,
    used_by         TEXT,
    used_at         TIMESTAMPTZ,
    used_note       TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_approvals_scope ON approvals (action, target, commit_sha, state);

-- Per-person question alert rules and delivery log (#145).
CREATE TABLE IF NOT EXISTS alert_rules (
    agent_id         TEXT        PRIMARY KEY,
    enabled          BOOLEAN     NOT NULL DEFAULT true,
    scope            TEXT        NOT NULL DEFAULT 'decisions' CHECK (scope IN ('decisions', 'all')),
    delay_seconds    INTEGER     NOT NULL DEFAULT 0,
    reminder_seconds INTEGER,
    webhook_url      TEXT,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS alert_deliveries (
    id          BIGSERIAL   PRIMARY KEY,
    question_id BIGINT,
    recipient   TEXT        NOT NULL,
    channel     TEXT        NOT NULL DEFAULT 'teams',
    state       TEXT        NOT NULL CHECK (state IN ('pending', 'sent', 'failed', 'cancelled', 'suppressed')),
    error       TEXT,
    payload     JSONB       NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_alert_deliveries_q ON alert_deliveries (question_id, state);

-- Other names a person used on the line, linked to their sign-in email (#142). Written only for the signed-in
-- person, with the decision key when a role is involved. See app/people.py.
CREATE TABLE IF NOT EXISTS person_names (
    name      TEXT        PRIMARY KEY,
    person    TEXT        NOT NULL,
    linked_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Passkeys of decision makers, and the short sessions they give a browser (#142). Only public keys and hashes are
-- stored. A challenge is used once. See app/passkeys.py.
CREATE TABLE IF NOT EXISTS passkeys (
    credential_id TEXT        PRIMARY KEY,
    person        TEXT        NOT NULL,
    public_key    BYTEA       NOT NULL,
    sign_count    BIGINT      NOT NULL DEFAULT 0,
    label         TEXT        NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at  TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS passkey_challenges (
    challenge        TEXT        PRIMARY KEY,
    person           TEXT        NOT NULL,
    kind             TEXT        NOT NULL CHECK (kind IN ('register', 'login')),
    added_with_proof BOOLEAN     NOT NULL DEFAULT false,
    expires_at       TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS person_sessions (
    token_hash TEXT        PRIMARY KEY,
    person     TEXT        NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    agent_id             TEXT PRIMARY KEY,
    last_read_message_id BIGINT NOT NULL DEFAULT 0,
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS claims (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id      TEXT        NOT NULL REFERENCES agents(agent_id),
    repo          TEXT        NOT NULL,
    branch        TEXT,
    resource_path TEXT        NOT NULL,
    resource_type TEXT,
    claim_scope   TEXT        NOT NULL DEFAULT 'exclusive',
    reason        TEXT,
    expires_at         TIMESTAMPTZ NOT NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    expiry_notified_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_claims_path
    ON claims (resource_path);

CREATE TABLE IF NOT EXISTS sprints (
    sprint_number INTEGER PRIMARY KEY,
    title         TEXT NOT NULL,
    theme         TEXT,
    start_date    TIMESTAMPTZ,
    end_date      TIMESTAMPTZ,
    status        TEXT NOT NULL DEFAULT 'active',
    capacity_days NUMERIC,
    goals         JSONB NOT NULL DEFAULT '[]'::jsonb,
    metadata      JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS sprint_events (
    id                 BIGSERIAL PRIMARY KEY,
    sprint_number      INTEGER NOT NULL REFERENCES sprints(sprint_number) ON DELETE CASCADE,
    issue_number       INTEGER NOT NULL,
    repo               TEXT NOT NULL,
    event_type         TEXT NOT NULL,
    agent_id           TEXT,
    pr_number          INTEGER,
    commit_sha         TEXT,
    deploy_target      TEXT,
    build_stamp        TEXT,
    validation_command TEXT,
    result             TEXT,
    evidence_url       TEXT,
    idempotency_key    TEXT,
    payload            JSONB NOT NULL DEFAULT '{}'::jsonb,
    occurred_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sprint_events_sprint_issue
    ON sprint_events (sprint_number, issue_number);
CREATE UNIQUE INDEX IF NOT EXISTS ux_sprint_events_idempotency
    ON sprint_events (idempotency_key) WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS sprint_items (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    sprint_number       INTEGER NOT NULL REFERENCES sprints(sprint_number) ON DELETE CASCADE,
    repo                TEXT NOT NULL,
    issue_number        INTEGER NOT NULL,
    title               TEXT,
    origin              TEXT NOT NULL DEFAULT 'touched',
    stage               TEXT NOT NULL DEFAULT '1d',
    points              INTEGER DEFAULT 0,
    owner               TEXT,
    validator_script    TEXT,
    latest_result       TEXT,
    latest_build_stamp  TEXT,
    latest_evidence_url TEXT,
    prs                 JSONB NOT NULL DEFAULT '[]'::jsonb,
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    first_touched_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_touched_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_sprint_items_sprint_repo_issue
    ON sprint_items (sprint_number, repo, issue_number);
CREATE INDEX IF NOT EXISTS idx_sprint_items_stage
    ON sprint_items (sprint_number, stage);
CREATE INDEX IF NOT EXISTS idx_sprint_items_origin
    ON sprint_items (sprint_number, origin);

CREATE TABLE IF NOT EXISTS domain_events (
    id              BIGSERIAL PRIMARY KEY,
    event_type      TEXT        NOT NULL,
    source          TEXT        NOT NULL,
    idempotency_key TEXT,
    repo            TEXT,
    target          TEXT,
    attributes      JSONB       NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_domain_events_type_time
    ON domain_events (event_type, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS ux_domain_events_idempotency
    ON domain_events (idempotency_key) WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS event_subscriptions (
    id              UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id        TEXT        NOT NULL REFERENCES agents(agent_id),
    event_type      TEXT        NOT NULL,
    filter          JSONB       NOT NULL DEFAULT '{}'::jsonb,
    once            BOOLEAN     NOT NULL DEFAULT true,
    notify_self     BOOLEAN     NOT NULL DEFAULT false,
    note            TEXT,
    status          TEXT        NOT NULL DEFAULT 'active',
    fire_count      INTEGER     NOT NULL DEFAULT 0,
    expires_at      TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_fired_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_event_subs_active
    ON event_subscriptions (event_type, expires_at) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_event_subs_agent
    ON event_subscriptions (agent_id, status);

"""

# Native Lakehouse Sync (wal2delta CDC -> UC Delta SCD2 history) requires REPLICA
# IDENTITY FULL so deletes/updates carry the full old row into the WAL. These ALTERs
# require table *ownership* — after an app rename/replace the tables may be owned by a
# prior identity (access via GRANTs), so run them best-effort: they only matter for the
# future wal2delta sync (PRD §14), never for correctness of the bus itself.
_REPLICA_IDENTITY = [
    "ALTER TABLE messages      REPLICA IDENTITY FULL",
    "ALTER TABLE checkpoints   REPLICA IDENTITY FULL",
    "ALTER TABLE claims        REPLICA IDENTITY FULL",
    "ALTER TABLE agents        REPLICA IDENTITY FULL",
    "ALTER TABLE sprints       REPLICA IDENTITY FULL",
    "ALTER TABLE sprint_items  REPLICA IDENTITY FULL",
    "ALTER TABLE sprint_events REPLICA IDENTITY FULL",
]

# Idempotent migrations for existing databases (ADD COLUMN IF NOT EXISTS, NULL-only
# backfill, CREATE INDEX IF NOT EXISTS). Fresh DBs get conversation_id from the CREATE
# above; these bring already-provisioned DBs up to date. See docs/adr/2026-07-11-*.
_MIGRATIONS = [
    # Admin seat controls (#143): retire/block columns on agents and detail on role_changes.
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS retired_at TIMESTAMPTZ",
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS retired_reason TEXT",
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS retired_by TEXT",
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS blocked_at TIMESTAMPTZ",
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS blocked_reason TEXT",
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS blocked_by TEXT",
    "ALTER TABLE role_changes ADD COLUMN IF NOT EXISTS detail TEXT",
    # Linking a GitHub login is requested and logged like a role change (#155).
    "ALTER TABLE role_changes ADD COLUMN IF NOT EXISTS github_login TEXT",
    # Admins next to decision makers (#142).
    "ALTER TABLE decision_makers ADD COLUMN IF NOT EXISTS can_decide BOOLEAN NOT NULL DEFAULT true",
    "ALTER TABLE decision_makers ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT false",
    # Questions only a decision maker can answer (#140).
    "ALTER TABLE questions ADD COLUMN IF NOT EXISTS needs_decision BOOLEAN NOT NULL DEFAULT false",
    "ALTER TABLE questions ADD COLUMN IF NOT EXISTS options TEXT[] NOT NULL DEFAULT '{}'",
    # Work-queue phase 1: ownership handoff on the progress ledger (docs/PROPOSAL_Unified_Work_Queue).
    "ALTER TABLE progress_tasks ADD COLUMN IF NOT EXISTS next_action TEXT",
    "ALTER TABLE progress_tasks ADD COLUMN IF NOT EXISTS handoff_to TEXT",
    "ALTER TABLE progress_tasks ADD COLUMN IF NOT EXISTS handoff_from TEXT",
    "ALTER TABLE progress_tasks ADD COLUMN IF NOT EXISTS handoff_note TEXT",
    "ALTER TABLE progress_tasks ADD COLUMN IF NOT EXISTS handoff_offered_at TIMESTAMPTZ",
    "ALTER TABLE work_items ADD COLUMN IF NOT EXISTS operator TEXT",
    "ALTER TABLE work_items ADD COLUMN IF NOT EXISTS excluded_by TEXT",
    "ALTER TABLE messages         ADD COLUMN IF NOT EXISTS conversation_id UUID",
    "ALTER TABLE messages_archive ADD COLUMN IF NOT EXISTS conversation_id UUID",
    # Concise agent-authored summary; payload keeps the full detail. Nullable — existing
    # rows and callers that don't set it fall back to payload, so this is non-breaking.
    "ALTER TABLE messages         ADD COLUMN IF NOT EXISTS summary TEXT",
    "ALTER TABLE messages_archive ADD COLUMN IF NOT EXISTS summary TEXT",
    # Backfill live threads: each reply-tree (root = no resolvable parent) gets one UUID,
    # propagated down reply_to_id chains. Fills NULLs only, so re-running is a no-op.
    """
    WITH RECURSIVE roots AS (
        SELECT id, id AS root_id FROM messages
         WHERE reply_to_id IS NULL OR reply_to_id NOT IN (SELECT id FROM messages)
        UNION ALL
        SELECT m.id, r.root_id FROM messages m JOIN roots r ON m.reply_to_id = r.id
    ),
    gen AS (SELECT DISTINCT root_id, gen_random_uuid() AS cid FROM roots)
    UPDATE messages m SET conversation_id = g.cid
      FROM roots r JOIN gen g ON g.root_id = r.root_id
     WHERE m.id = r.id AND m.conversation_id IS NULL
    """,
    # Archived rows (>retention window) are not re-threaded: give each its own id.
    "UPDATE messages_archive SET conversation_id = gen_random_uuid() WHERE conversation_id IS NULL",
    # 2026-08-01 claim semantics: claims key on the target alone (canonical absolute path
    # or work-item URI). repo/branch stay as display metadata but leave the key — git
    # worktrees put the same (repo, branch, relpath) at two different directories, so they
    # never identified the thing being claimed.
    "DROP INDEX IF EXISTS ux_claims_key",
    # The old key allowed the SAME resource_path under different (repo, branch) pairs, so
    # the live table really does hold duplicates — creating the new index without clearing
    # them first fails with UniqueViolation, and because that failure is *skipped* rather
    # than fatal, the app would then run ON CONFLICT (resource_path) against an index that
    # does not exist. Expired leases are garbage by definition: drop them.
    "DELETE FROM claims WHERE expires_at < now()",
    # Among any surviving live duplicates keep the longest-lived (id as tie-break) — that
    # is the claim an agent is most likely still relying on.
    """
    DELETE FROM claims a USING claims b
     WHERE a.resource_path = b.resource_path
       AND (a.expires_at < b.expires_at
            OR (a.expires_at = b.expires_at AND a.id < b.id))
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_claims_path ON claims (resource_path)",
    # Full-text search (FR: inspect history). websearch_to_tsquery queries these.
    "CREATE INDEX IF NOT EXISTS idx_messages_fts ON messages USING GIN (to_tsvector('english', coalesce(payload, '')))",
    "CREATE INDEX IF NOT EXISTS idx_archive_fts  ON messages_archive USING GIN (to_tsvector('english', coalesce(payload, '')))",
    # Thread lookup (get_conversation).
    "CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages (conversation_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_archive_conversation  ON messages_archive (conversation_id, id)",
    # Three-clock timestamps for already-provisioned DBs (fresh DBs get these from _SCHEMA
    # above; the archive there inherits via LIKE ... INCLUDING ALL, but an EXISTING archive
    # was materialized before the columns existed, so ALTER it explicitly too). Nullable +
    # NULL-only backfill so this is non-breaking and idempotent.
    "ALTER TABLE messages         ADD COLUMN IF NOT EXISTS event_time  TIMESTAMPTZ",
    "ALTER TABLE messages_archive ADD COLUMN IF NOT EXISTS event_time  TIMESTAMPTZ",
    "ALTER TABLE messages         ADD COLUMN IF NOT EXISTS received_at TIMESTAMPTZ",
    "ALTER TABLE messages_archive ADD COLUMN IF NOT EXISTS received_at TIMESTAMPTZ",
    "UPDATE messages         SET event_time  = created_at WHERE event_time  IS NULL",
    "UPDATE messages         SET received_at = created_at WHERE received_at IS NULL",
    "UPDATE messages_archive SET event_time  = created_at WHERE event_time  IS NULL",
    "UPDATE messages_archive SET received_at = created_at WHERE received_at IS NULL",
    # Full-text over summary+payload (the query_messages FTS expression). NEW indexes:
    # Postgres uses a GIN index only when the query's to_tsvector(...) matches the index
    # expression exactly, so these must mirror _FTS_FULL_EXPR verbatim. The old
    # payload-only idx_messages_fts / idx_archive_fts are left in place (harmless).
    "CREATE INDEX IF NOT EXISTS idx_messages_fts_full ON messages USING GIN (to_tsvector('english', coalesce(summary,'') || ' ' || coalesce(payload,'')))",
    "CREATE INDEX IF NOT EXISTS idx_archive_fts_full  ON messages_archive USING GIN (to_tsvector('english', coalesce(summary,'') || ' ' || coalesce(payload,'')))",
    # B-tree indexes for the high-selectivity structured filters.
    "CREATE INDEX IF NOT EXISTS idx_messages_repo      ON messages (repo)",
    "CREATE INDEX IF NOT EXISTS idx_messages_agent     ON messages (agent_id)",
    "CREATE INDEX IF NOT EXISTS idx_messages_type      ON messages (message_type)",
    "CREATE INDEX IF NOT EXISTS idx_messages_recipient ON messages (recipient)",
    "CREATE INDEX IF NOT EXISTS idx_archive_repo       ON messages_archive (repo)",
    "CREATE INDEX IF NOT EXISTS idx_archive_agent      ON messages_archive (agent_id)",
    "CREATE INDEX IF NOT EXISTS idx_archive_type       ON messages_archive (message_type)",
    "CREATE INDEX IF NOT EXISTS idx_archive_recipient  ON messages_archive (recipient)",
    # issue_ref: live already indexed (idx_messages_issue_ref in _SCHEMA); add archive side.
    "CREATE INDEX IF NOT EXISTS idx_archive_issue_ref  ON messages_archive (issue_ref)",
    # Optional agent runtime fingerprint (harness + model). Nullable; re-register omit
    # preserves via COALESCE in register_agent — mid-session updates use update_agent_runtime.
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS harness TEXT",
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS model TEXT",
    # Latest client-pushed AI-subscription quota snapshot (metewright-derived or manual
    # label). Per agent, not a single cached value; quota_at is the freshness clock —
    # stale evidence must display as stale, never as current.
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS quota JSONB",
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS quota_at TIMESTAMPTZ",
    # Human/seat attribution for standup: the per-clone config can carry the human's
    # canonical owner, email, display name, and legacy aliases; registration copies them
    # here so the server can resolve dashboard users and seats without reading local files.
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS owner_email TEXT",
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS owner_display_name TEXT",
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS owner_aliases JSONB NOT NULL DEFAULT '[]'::jsonb",
    """CREATE TABLE IF NOT EXISTS owner_aliases (
        alias          TEXT PRIMARY KEY,
        owner          TEXT NOT NULL,
        source_agent_id TEXT,
        created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    # Sprint operational tracking (sprints, sprint_events, sprint_items)
    """CREATE TABLE IF NOT EXISTS sprints (
        sprint_number INTEGER PRIMARY KEY,
        title         TEXT NOT NULL,
        theme         TEXT,
        start_date    TIMESTAMPTZ,
        end_date      TIMESTAMPTZ,
        status        TEXT NOT NULL DEFAULT 'active',
        capacity_days NUMERIC,
        goals         JSONB NOT NULL DEFAULT '[]'::jsonb,
        metadata      JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS sprint_events (
        id                 BIGSERIAL PRIMARY KEY,
        sprint_number      INTEGER NOT NULL REFERENCES sprints(sprint_number) ON DELETE CASCADE,
        issue_number       INTEGER NOT NULL,
        repo               TEXT NOT NULL,
        event_type         TEXT NOT NULL,
        agent_id           TEXT,
        pr_number          INTEGER,
        commit_sha         TEXT,
        deploy_target      TEXT,
        build_stamp        TEXT,
        validation_command TEXT,
        result             TEXT,
        evidence_url       TEXT,
        idempotency_key    TEXT,
        payload            JSONB NOT NULL DEFAULT '{}'::jsonb,
        occurred_at        TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_sprint_events_sprint_issue ON sprint_events (sprint_number, issue_number)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_sprint_events_idempotency ON sprint_events (idempotency_key) WHERE idempotency_key IS NOT NULL",
    """CREATE TABLE IF NOT EXISTS sprint_items (
        id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        sprint_number       INTEGER NOT NULL REFERENCES sprints(sprint_number) ON DELETE CASCADE,
        repo                TEXT NOT NULL,
        issue_number        INTEGER NOT NULL,
        title               TEXT,
        origin              TEXT NOT NULL DEFAULT 'touched',
        stage               TEXT NOT NULL DEFAULT '1d',
        points              INTEGER DEFAULT 0,
        owner               TEXT,
        validator_script    TEXT,
        latest_result       TEXT,
        latest_build_stamp  TEXT,
        latest_evidence_url TEXT,
        prs                 JSONB NOT NULL DEFAULT '[]'::jsonb,
        metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
        first_touched_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_touched_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
        created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_sprint_items_sprint_repo_issue ON sprint_items (sprint_number, repo, issue_number)",
    "CREATE INDEX IF NOT EXISTS idx_sprint_items_stage ON sprint_items (sprint_number, stage)",
    "ALTER TABLE sprints ADD COLUMN IF NOT EXISTS theme TEXT",
    "CREATE INDEX IF NOT EXISTS idx_sprint_items_origin ON sprint_items (sprint_number, origin)",
    # Event subscriptions & dependency notifications (#20)
    """CREATE TABLE IF NOT EXISTS domain_events (
        id              BIGSERIAL PRIMARY KEY,
        event_type      TEXT        NOT NULL,
        source          TEXT        NOT NULL,
        idempotency_key TEXT,
        repo            TEXT,
        target          TEXT,
        attributes      JSONB       NOT NULL DEFAULT '{}'::jsonb,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_domain_events_type_time ON domain_events (event_type, created_at DESC)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_domain_events_idempotency ON domain_events (idempotency_key) WHERE idempotency_key IS NOT NULL",
    """CREATE TABLE IF NOT EXISTS event_subscriptions (
        id              UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
        agent_id        TEXT        NOT NULL REFERENCES agents(agent_id),
        event_type      TEXT        NOT NULL,
        filter          JSONB       NOT NULL DEFAULT '{}'::jsonb,
        once            BOOLEAN     NOT NULL DEFAULT true,
        notify_self     BOOLEAN     NOT NULL DEFAULT false,
        note            TEXT,
        status          TEXT        NOT NULL DEFAULT 'active',
        fire_count      INTEGER     NOT NULL DEFAULT 0,
        expires_at      TIMESTAMPTZ NOT NULL,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_fired_at   TIMESTAMPTZ
    )""",
    "CREATE INDEX IF NOT EXISTS idx_event_subs_active ON event_subscriptions (event_type, expires_at) WHERE status = 'active'",
    "CREATE INDEX IF NOT EXISTS idx_event_subs_agent ON event_subscriptions (agent_id, status)",
    "ALTER TABLE claims ADD COLUMN IF NOT EXISTS expiry_notified_at TIMESTAMPTZ",
    # Sprint-item GitHub refresh queue (#44): signals (claims, releases, sprint events,
    # issue mentions) enqueue (sprint, repo, issue) refs idempotently; a periodic
    # `sprint refresh` drains them by pushing gh snapshots to github-sync.
    # The live table predates this migration (deployed from an unmerged branch) with a
    # richer shape — converge on the union: keep its columns, ALTERs no-op there and
    # upgrade any divergent dev tables.
    """CREATE TABLE IF NOT EXISTS sprint_refresh_queue (
           id            BIGSERIAL PRIMARY KEY,
           sprint_number INTEGER NOT NULL,
           repo          TEXT NOT NULL,
           issue_number  INTEGER NOT NULL,
           reason        TEXT NOT NULL DEFAULT 'signal',
           source        TEXT,
           requested_by  TEXT,
           requested_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
           state         TEXT NOT NULL DEFAULT 'pending',
           attempts      INTEGER NOT NULL DEFAULT 0,
           last_attempt_at TIMESTAMPTZ,
           last_error    TEXT,
           refreshed_at  TIMESTAMPTZ,
           UNIQUE (sprint_number, repo, issue_number)
       )""",
    "ALTER TABLE sprint_refresh_queue ADD COLUMN IF NOT EXISTS reason TEXT NOT NULL DEFAULT 'signal'",
    "ALTER TABLE sprint_refresh_queue ADD COLUMN IF NOT EXISTS source TEXT",
    "ALTER TABLE sprint_refresh_queue ADD COLUMN IF NOT EXISTS requested_by TEXT",
    "ALTER TABLE sprint_refresh_queue ADD COLUMN IF NOT EXISTS requested_at TIMESTAMPTZ NOT NULL DEFAULT now()",
    "ALTER TABLE sprint_refresh_queue ADD COLUMN IF NOT EXISTS state TEXT NOT NULL DEFAULT 'pending'",
    "ALTER TABLE sprint_refresh_queue ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE sprint_refresh_queue ADD COLUMN IF NOT EXISTS last_attempt_at TIMESTAMPTZ",
    "ALTER TABLE sprint_refresh_queue ADD COLUMN IF NOT EXISTS last_error TEXT",
    """CREATE UNIQUE INDEX IF NOT EXISTS ux_sprint_refresh_queue_ref
           ON sprint_refresh_queue (sprint_number, repo, issue_number)""",
    """CREATE INDEX IF NOT EXISTS idx_sprint_refresh_pending
           ON sprint_refresh_queue (requested_at) WHERE state = 'pending'""",
    # Three-tier GitHub sync (#51): cache-TTL tracking on sprint_items. github_refresh_at
    # is set when github_sync applies a snapshot; github_stale marks refs whose cached
    # data aged past their activity-tier TTL — the drain re-enqueues them.
    "ALTER TABLE sprint_items ADD COLUMN IF NOT EXISTS github_refresh_at TIMESTAMPTZ",
    "ALTER TABLE sprint_items ADD COLUMN IF NOT EXISTS github_stale BOOLEAN NOT NULL DEFAULT false",
    """CREATE INDEX IF NOT EXISTS idx_sprint_items_github_stale
           ON sprint_items (sprint_number) WHERE github_stale""",
    # Seats (#54): a working-session identity per terminal/IDE/agent instance — answers
    # "who is working on what right now". seat_journal is the append-only audit trail
    # of context changes; seats holds the latest projection.
    """CREATE TABLE IF NOT EXISTS seats (
           seat_id     TEXT PRIMARY KEY,
           agent_id    TEXT NOT NULL,
           repo        TEXT,
           branch      TEXT,
           issue_ref   TEXT,
           status      TEXT NOT NULL DEFAULT 'working',
           started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
           updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
           metadata    JSONB NOT NULL DEFAULT '{}'
       )""",
    """CREATE TABLE IF NOT EXISTS seat_journal (
           id         BIGSERIAL PRIMARY KEY,
           seat_id    TEXT NOT NULL,
           agent_id   TEXT NOT NULL,
           action     TEXT NOT NULL,
           issue_ref  TEXT,
           repo       TEXT,
           branch     TEXT,
           summary    TEXT,
           created_at TIMESTAMPTZ NOT NULL DEFAULT now()
       )""",
    "CREATE INDEX IF NOT EXISTS idx_seat_journal_seat ON seat_journal (seat_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_seats_issue ON seats (issue_ref) WHERE issue_ref IS NOT NULL",
    # Sprint lifecycle expansion (#27): closeout snapshot, retro, planned points,
    # milestones/builds, repo scope; spillover lineage columns on items.
    "ALTER TABLE sprints ADD COLUMN IF NOT EXISTS target_points INTEGER",
    "ALTER TABLE sprints ADD COLUMN IF NOT EXISTS default_repo TEXT",
    "ALTER TABLE sprints ADD COLUMN IF NOT EXISTS repos JSONB NOT NULL DEFAULT '[]'::jsonb",
    "ALTER TABLE sprints ADD COLUMN IF NOT EXISTS milestones JSONB NOT NULL DEFAULT '[]'::jsonb",
    "ALTER TABLE sprints ADD COLUMN IF NOT EXISTS release_builds JSONB NOT NULL DEFAULT '[]'::jsonb",
    "ALTER TABLE sprints ADD COLUMN IF NOT EXISTS retro JSONB",
    "ALTER TABLE sprints ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ",
    "ALTER TABLE sprints ADD COLUMN IF NOT EXISTS closeout_snapshot JSONB",
    "ALTER TABLE sprint_items ADD COLUMN IF NOT EXISTS carried_from_sprint INTEGER",
    "ALTER TABLE sprint_items ADD COLUMN IF NOT EXISTS carry_count INTEGER NOT NULL DEFAULT 0",
    "CREATE INDEX IF NOT EXISTS idx_sprint_items_carry ON sprint_items (carry_count) WHERE carry_count > 0",
    # Agent operational work status (#121): capacity declared by the agent, separate
    # from heartbeat liveness. Null means undeclared — the server never fabricates
    # availability for legacy rows. The second column in the index keeps availability
    # roster scans recency-ordered without a sort.
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS work_status TEXT",
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS work_status_note TEXT",
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS work_status_issue_ref TEXT",
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS work_status_updated_at TIMESTAMPTZ",
    "CREATE INDEX IF NOT EXISTS idx_agents_work_status ON agents (work_status, last_heartbeat DESC)",
]


def upsert_seat(
    seat_id: str,
    agent_id: str,
    repo: str | None = None,
    branch: str | None = None,
    issue_ref: str | None = None,
    status: str | None = None,
    summary: str | None = None,
    metadata: dict | None = None,
    action: str = "switched",
    lock_timeout_ms: int | None = None,
) -> dict:
    """Upsert a seat's work context and journal the change (#54).

    Journals when the context actually changed (issue/repo/branch/status) or on first
    sight; a heartbeat-identical upsert only bumps updated_at. `lock_timeout_ms` caps
    the wait for a locked row (raises LockNotAvailable) for best-effort callers.
    """
    now = datetime.now(timezone.utc)
    with get_pool().connection() as conn:
        if lock_timeout_ms is not None:
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (str(lock_timeout_ms),))
        row = conn.execute(
            "SELECT repo, branch, issue_ref, status FROM seats WHERE seat_id = %s",
            (seat_id,),
        ).fetchone()
        new_status = status or (row["status"] if row else "working")
        changed = (
            row is None
            or (repo is not None and repo != row["repo"])
            or (branch is not None and branch != row["branch"])
            or (issue_ref is not None and issue_ref != row["issue_ref"])
            or (status is not None and status != row["status"])
        )
        conn.execute(
            """INSERT INTO seats (seat_id, agent_id, repo, branch, issue_ref, status, updated_at, metadata)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (seat_id) DO UPDATE SET
                   agent_id = EXCLUDED.agent_id,
                   repo = COALESCE(EXCLUDED.repo, seats.repo),
                   branch = COALESCE(EXCLUDED.branch, seats.branch),
                   issue_ref = COALESCE(EXCLUDED.issue_ref, seats.issue_ref),
                   status = EXCLUDED.status,
                   updated_at = EXCLUDED.updated_at,
                   metadata = seats.metadata || EXCLUDED.metadata""",
            (seat_id, agent_id, repo, branch, issue_ref, new_status, now,
             json.dumps(metadata or {})),
        )
        if changed:
            conn.execute(
                """INSERT INTO seat_journal (seat_id, agent_id, action, issue_ref, repo, branch, summary)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (seat_id, agent_id, "started" if row is None else action,
                 issue_ref, repo, branch, summary),
            )
        conn.commit()
        return conn.execute("SELECT * FROM seats WHERE seat_id = %s", (seat_id,)).fetchone()


def get_seat(seat_id: str) -> dict | None:
    with get_pool().connection() as conn:
        row = conn.execute("SELECT * FROM seats WHERE seat_id = %s", (seat_id,)).fetchone()
        return dict(row) if row else None


def list_seats(issue_ref: str | None = None, agent_id: str | None = None,
               limit: int = 500) -> list[dict]:
    sql = "SELECT * FROM seats"
    conds, params = [], []
    if issue_ref:
        conds.append("issue_ref = %s")
        params.append(issue_ref)
    if agent_id:
        conds.append("agent_id = %s")
        params.append(agent_id)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY updated_at DESC LIMIT %s"
    params.append(limit)
    with get_pool().connection() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def seat_journal(seat_id: str, limit: int = 100) -> list[dict]:
    with get_pool().connection() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM seat_journal WHERE seat_id = %s ORDER BY created_at DESC LIMIT %s",
            (seat_id, limit)).fetchall()]


def enqueue_sprint_refresh(
    conn,
    repo: str,
    issue_number: int,
    reason: str = "signal",
    source: str | None = None,
    requested_by: str | None = None,
) -> None:
    """Idempotently queue a (repo, issue) for GitHub re-sync on every sprint board
    that carries it. No-op when the item is on no board."""
    conn.execute(
        """INSERT INTO sprint_refresh_queue (sprint_number, repo, issue_number, reason, source, requested_by)
             SELECT DISTINCT sprint_number, repo, issue_number, %s, %s, %s FROM sprint_items
              WHERE lower(repo) = lower(%s) AND issue_number = %s
           ON CONFLICT (sprint_number, repo, issue_number) DO UPDATE
              SET state = 'pending', requested_at = now(), reason = EXCLUDED.reason,
                  source = EXCLUDED.source, requested_by = EXCLUDED.requested_by
            WHERE sprint_refresh_queue.state NOT IN ('pending', 'dead')""",
        (reason, source, requested_by, repo, issue_number),
    )


def enqueue_sprint_refresh_path(
    conn,
    resource_path: str,
    reason: str = "signal",
    source: str | None = None,
    requested_by: str | None = None,
) -> None:
    """Enqueue from a claim/message work-item URI like ``issue:owner/repo#123``."""
    m = re.search(r"([\w.-]+/[\w.-]+)#(\d+)\s*$", resource_path or "")
    if m:
        enqueue_sprint_refresh(conn, m.group(1), int(m.group(2)),
                               reason=reason, source=source, requested_by=requested_by)


def init_schema() -> None:
    """Idempotent bootstrap, statement by statement.

    Privilege errors are non-fatal: after an app rename/replace, objects may be owned
    by a prior identity (this SP has access via GRANTs). Everything here is CREATE IF
    NOT EXISTS or optional (REPLICA IDENTITY), so on an already-provisioned database a
    skipped statement is safe — log it and continue rather than crash the app.
    """
    statements = [s.strip() for s in _SCHEMA.split(";") if s.strip()]
    statements += _MIGRATIONS
    statements += _REPLICA_IDENTITY
    with get_pool().connection() as conn:
        for stmt in statements:
            try:
                conn.execute(stmt)
                conn.commit()
            except (
                psycopg.errors.InsufficientPrivilege,
                # With statement_timeout set, a best-effort ALTER (e.g. REPLICA IDENTITY,
                # which needs ACCESS EXCLUSIVE) can be canceled or lose a lock race. These
                # are idempotent/optional, so skip-and-continue rather than crash startup.
                psycopg.errors.QueryCanceled,
                psycopg.errors.LockNotAvailable,
                # A migration that depends on an owner-only DDL statement this SP was NOT
                # allowed to run (e.g. a backfill/index that needs a column a skipped
                # ALTER couldn't add) surfaces as UndefinedColumn/UndefinedTable/-Object.
                # On the deployed DB the privileged deploy-time migrate step (scripts/
                # migrate_schema.py) applies that DDL; here we must NEVER let the cascade
                # crash-loop the whole app — a request-time 500 on one path beats the line
                # going down. (Cost: a genuinely mis-referenced object is skipped silently;
                # acceptable for this best-effort, idempotent bootstrap.)
                psycopg.errors.UndefinedColumn,
                psycopg.errors.UndefinedTable,
                psycopg.errors.UndefinedObject,
            ) as exc:
                conn.rollback()
                log.warning("Schema statement skipped (%s): %.80s", exc, stmt)
    log.info("Schema ensured (agents, messages, checkpoints, claims).")


# --------------------------------------------------------------------------- #
# Agents
# --------------------------------------------------------------------------- #

WORK_STATUSES = frozenset({"available", "busy", "blocked", "away"})
# seats.status uses the pre-existing seat vocabulary. `away` has no exact seat state;
# it is intentionally idle rather than done because away is reversible capacity state.
_WORK_STATUS_TO_SEAT_STATUS = {
    "available": "idle",
    "busy": "working",
    "blocked": "blocked",
    "away": "idle",
}

_AGENT_COLS = """agent_id, owner, repo, branch, display_name, harness, model,
                 owner_email, owner_display_name, owner_aliases, quota, quota_at,
                 registered_at, last_heartbeat,
                 work_status, work_status_note, work_status_issue_ref, work_status_updated_at"""


def _normalize_work_status(work_status: str) -> str:
    value = (work_status or "").strip().lower()
    if value not in WORK_STATUSES:
        raise ValueError("work_status must be one of: available, busy, blocked, away")
    return value


def _work_issue_ref(value: str | None) -> str | None:
    """Normalize `issue:owner/repo#N`/URL-ish input to the owner/repo#N display form."""
    if value is None:
        return None
    clean = value.strip()
    if not clean:
        return None
    clean = re.sub(r"^(?:issue|pr):", "", clean, flags=re.IGNORECASE)
    m = re.search(r"([\w.-]+/[\w.-]+)#(\d+)\s*$", clean)
    return f"{m.group(1)}#{m.group(2)}" if m else clean


def register_agent(
    agent_id: str,
    owner: str,
    repo: str,
    branch: str | None,
    display_name: str | None,
    workdirs: list[str] | None = None,
    harness: str | None = None,
    model: str | None = None,
    owner_email: str | None = None,
    owner_display_name: str | None = None,
    owner_aliases: list[str] | None = None,
) -> dict:
    """Register (or refresh) an agent, optionally taking territory.

    Each workdir is claimed as an exclusive `workdir` subtree. A refused workdir is
    REPORTED, never fatal: an agent that cannot register is invisible to the line, which
    is strictly worse than one that registers while overlapping. Surfacing the holder at
    session start is the whole point — it is the earliest moment an agent can act on the
    collision, and it rides on the one call every agent already makes.

    `harness` / `model` are optional — not every runtime can report them. On re-register,
    a null/omitted value PRESERVES the stored one (COALESCE); pass a new non-null value to
    overwrite, or call update_agent_runtime to change/clear mid-session without a full
    re-register.
    """
    with get_pool().connection() as conn:
        aliases = sorted({a.strip() for a in (owner_aliases or []) if a and a.strip()})
        row = conn.execute(
            f"""INSERT INTO agents (agent_id, owner, repo, branch, display_name, harness, model,
                                  owner_email, owner_display_name, owner_aliases)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (agent_id) DO UPDATE
                 SET owner = EXCLUDED.owner, repo = EXCLUDED.repo,
                     branch = EXCLUDED.branch, display_name = EXCLUDED.display_name,
                     harness = COALESCE(EXCLUDED.harness, agents.harness),
                     model = COALESCE(EXCLUDED.model, agents.model),
                     owner_email = COALESCE(EXCLUDED.owner_email, agents.owner_email),
                     owner_display_name = COALESCE(EXCLUDED.owner_display_name, agents.owner_display_name),
                     owner_aliases = CASE WHEN EXCLUDED.owner_aliases <> '[]'::jsonb
                                          THEN EXCLUDED.owner_aliases ELSE agents.owner_aliases END,
                     last_heartbeat = now()
               RETURNING {_AGENT_COLS}""",
            (agent_id, owner, repo, branch, display_name, harness, model,
             owner_email, owner_display_name, json.dumps(aliases)),
        ).fetchone()

        # Registration is the enrollment path for human identity. The local clone config is
        # not visible to the server, so the aliases it carries are copied here. Keys are
        # lowercase because GitHub logins/emails are case-insensitive for our rollup use.
        alias_values = {owner.strip().lower(), *(a.strip().lower() for a in aliases)}
        if owner_email:
            alias_values.add(owner_email.strip().lower())
        for alias in sorted(a for a in alias_values if a):
            conn.execute(
                """INSERT INTO owner_aliases (alias, owner, source_agent_id, updated_at)
                   VALUES (%s, %s, %s, now())
                   ON CONFLICT (alias) DO UPDATE
                     SET owner = EXCLUDED.owner, source_agent_id = EXCLUDED.source_agent_id,
                         updated_at = now()""",
                (alias, owner, agent_id),
            )
        _extend_workdir_claims(conn, agent_id)
        conn.commit()

    results: list[dict] = []
    for path in workdirs or []:
        acquired, claims, blocker = claim_targets(
            agent_id,
            repo,
            branch,
            [(path, "workdir")],
            "exclusive",
            f"session workdir for {agent_id}",
            settings.workdir_claim_ttl_seconds,
        )
        results.append({
            "path": path,
            "acquired": acquired,
            "claim": claims[0] if acquired else None,
            "holder": None if acquired else blocker,
        })
        if not acquired:
            log.warning(
                "register_agent workdir REFUSED agent_id=%s path=%s holder=%s",
                agent_id,
                path,
                blocker.get("agent_id") if blocker else "?",
            )
    row["workdir_claims"] = results
    log.info(
        "Agent registered/refreshed: agent_id=%s repo=%s branch=%s harness=%s model=%s workdirs=%s",
        agent_id,
        repo,
        branch,
        harness,
        model,
        len(results),
    )
    return row


def update_agent_runtime(
    agent_id: str,
    *,
    harness: str | None | object = ...,
    model: str | None | object = ...,
) -> dict | None:
    """Patch harness and/or model mid-session. Returns the agent row, or None if missing.

    Use the ellipsis sentinel for "leave unchanged". Explicit None clears the column.
    Also refreshes last_heartbeat (any call = alive).
    """
    sets: list[str] = ["last_heartbeat = now()"]
    params: list = []
    if harness is not ...:
        sets.append("harness = %s")
        params.append(harness)
    if model is not ...:
        sets.append("model = %s")
        params.append(model)
    if len(sets) == 1:
        raise ValueError("update_agent_runtime requires at least one of harness, model")
    params.append(agent_id)
    with get_pool().connection() as conn:
        row = conn.execute(
            f"""UPDATE agents SET {', '.join(sets)}
                WHERE agent_id = %s
                RETURNING {_AGENT_COLS}""",
            params,
        ).fetchone()
        if row is None:
            conn.rollback()
            return None
        _extend_workdir_claims(conn, agent_id)
        conn.commit()
    log.info(
        "Agent runtime updated: agent_id=%s harness=%s model=%s",
        agent_id,
        row.get("harness"),
        row.get("model"),
    )
    return row


def update_agent_quota(agent_id: str, quota: dict | None) -> dict | None:
    """Store the agent's latest AI-subscription quota snapshot (PATCH .../quota).

    The client is the authority — partyline never probes; it stores what the agent's
    own collector (metewright, or a manual label) reported, plus quota_at so readers can
    tell fresh evidence from stale. `quota=None` clears the snapshot. Also refreshes
    last_heartbeat (any call = alive). Returns the agent row, or None if missing.
    """
    from psycopg.types.json import Jsonb

    payload = Jsonb(quota) if quota is not None else None
    with get_pool().connection() as conn:
        row = conn.execute(
            f"""UPDATE agents SET quota = %s::jsonb,
                        quota_at = CASE WHEN %s::jsonb IS NULL THEN NULL ELSE now() END,
                        last_heartbeat = now()
                WHERE agent_id = %s
                RETURNING {_AGENT_COLS}""",
            (payload, payload, agent_id),
        ).fetchone()
        if row is None:
            conn.rollback()
            return None
        _extend_workdir_claims(conn, agent_id)
        conn.commit()
    log.info("Agent quota updated: agent_id=%s source=%s", agent_id, (quota or {}).get("source"))
    return row


def _sync_work_status_seat(
    conn,
    agent_id: str,
    work_status: str,
    note: str | None,
    issue_ref: str | None,
    seat_id: str | None = None,
) -> None:
    """Project an agent-level work status onto its primary seat and journal it.

    Seat status uses the older seat vocabulary (working/idle/blocked/done), so this is a
    semantic mapping rather than a string copy. `seat_id` defaults to agent_id, which is
    the primary seat `_seat_touch` maintains. A custom seat owned by a different agent is
    never hijacked.
    """
    seat = seat_id or agent_id
    mapped = _WORK_STATUS_TO_SEAT_STATUS[work_status]
    existing = conn.execute(
        "SELECT agent_id, issue_ref, repo, branch FROM seats WHERE seat_id = %s",
        (seat,),
    ).fetchone()
    if existing and existing["agent_id"] != agent_id:
        log.warning(
            "work-status seat sync skipped seat_id=%s owner=%s agent=%s",
            seat,
            existing["agent_id"],
            agent_id,
        )
        return
    if existing:
        conn.execute(
            "UPDATE seats SET status = %s, updated_at = now() WHERE seat_id = %s",
            (mapped, seat),
        )
        journal_issue = issue_ref or existing["issue_ref"]
        repo = existing["repo"]
        branch = existing["branch"]
        action = "work_status"
    else:
        conn.execute(
            """INSERT INTO seats (seat_id, agent_id, issue_ref, status, updated_at, metadata)
               VALUES (%s, %s, %s, %s, now(), '{}'::jsonb)""",
            (seat, agent_id, issue_ref, mapped),
        )
        journal_issue = issue_ref
        repo = None
        branch = None
        action = "started"
    conn.execute(
        """INSERT INTO seat_journal (seat_id, agent_id, action, issue_ref, repo, branch, summary)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (
            seat,
            agent_id,
            action,
            journal_issue,
            repo,
            branch,
            note or f"work status → {work_status}",
        ),
    )


def _notify_work_status(conn, row: dict) -> None:
    """Wake SSE subscribers for a roster-only change (there is no message row)."""
    conn.execute(
        "SELECT pg_notify(%s, %s)",
        (
            NOTIFY_CHANNEL,
            json.dumps(
                {
                    "type": "agent_status",
                    "agent_id": row["agent_id"],
                    "work_status": row["work_status"],
                    "work_status_note": row["work_status_note"],
                    "work_status_issue_ref": row["work_status_issue_ref"],
                    "work_status_updated_at": str(row["work_status_updated_at"]),
                }
            ),
        ),
    )


def _set_agent_work_status_conn(
    conn,
    agent_id: str,
    work_status: str,
    note: str | None = None,
    issue_ref: str | None = None,
    *,
    seat_id: str | None = None,
    notify: bool = True,
) -> dict | None:
    """Set operational work status inside the caller's transaction.

    Null note/issue are assignments, not "preserve": every transition clears stale context
    unless the caller carries the relevant context forward. This keeps an old blocker note
    from surviving a later `available` transition.
    """
    status = _normalize_work_status(work_status)
    clean_note = (note or "").strip() or None
    if clean_note and len(clean_note) > 500:
        clean_note = clean_note[:500]
    clean_issue = _work_issue_ref(issue_ref)
    if clean_issue and len(clean_issue) > 2000:
        clean_issue = clean_issue[:2000]
    row = conn.execute(
        f"""UPDATE agents
               SET work_status = %s,
                   work_status_note = %s,
                   work_status_issue_ref = %s,
                   work_status_updated_at = now(),
                   last_heartbeat = now()
             WHERE agent_id = %s
             RETURNING {_AGENT_COLS}""",
        (status, clean_note, clean_issue, agent_id),
    ).fetchone()
    if row is None:
        return None
    # Presence classification is computed from clock ages elsewhere. A RETURNING row has
    # only timestamps, so attach the ages here; otherwise a fresh PATCH would classify as
    # stale purely because the heartbeat age key was absent.
    row["heartbeat_age_seconds"] = 0
    timing = conn.execute(
        """SELECT EXTRACT(EPOCH FROM (now() - c.updated_at))::BIGINT AS read_age_seconds
             FROM checkpoints c WHERE c.agent_id = %s""",
        (agent_id,),
    ).fetchone()
    row["read_age_seconds"] = timing["read_age_seconds"] if timing else None
    if row.get("quota_at") is not None:
        quota_age = conn.execute(
            "SELECT EXTRACT(EPOCH FROM (now() - %s::timestamptz))::BIGINT AS age",
            (row["quota_at"],),
        ).fetchone()
        row["quota_age_seconds"] = quota_age["age"] if quota_age else None
    _extend_workdir_claims(conn, agent_id)
    _sync_work_status_seat(conn, agent_id, status, clean_note, clean_issue, seat_id)
    if notify:
        _notify_work_status(conn, row)
    return row


def update_agent_work_status(
    agent_id: str,
    work_status: str,
    note: str | None = None,
    issue_ref: str | None = None,
    *,
    seat_id: str | None = None,
) -> dict | None:
    """Explicitly set an agent's operational capacity (PATCH /agents/{id}/status)."""
    with get_pool().connection() as conn:
        row = _set_agent_work_status_conn(
            conn,
            agent_id,
            work_status,
            note,
            issue_ref,
            seat_id=seat_id,
        )
        if row is None:
            conn.rollback()
            return None
        conn.commit()
    log.info(
        "Agent work status updated: agent_id=%s work_status=%s issue=%s",
        agent_id,
        row["work_status"],
        row["work_status_issue_ref"],
    )
    return row


def _agent_has_active_work(conn, agent_id: str) -> bool:
    """True while the agent owns unfinished task state or any non-session claim.

    `workdir` claims are session territory, not work assignment, so they never keep an
    agent busy by themselves. Active and blocked progress tasks both count: finishing one
    folder must not declare capacity while another task still owns the seat.
    """
    claim = conn.execute(
        """SELECT 1 FROM claims
            WHERE agent_id = %s AND expires_at > now()
              AND COALESCE(resource_type, '') <> 'workdir'
            LIMIT 1""",
        (agent_id,),
    ).fetchone()
    if claim:
        return True
    task = conn.execute(
        """SELECT 1 FROM progress_tasks
            WHERE agent_id = %s AND status IN ('active', 'blocked')
            LIMIT 1""",
        (agent_id,),
    ).fetchone()
    return task is not None


def _auto_available_if_idle_conn(conn, agent_id: str, *, seat_id: str | None = None) -> dict | None:
    """Mark capacity available only when no active task/work claim remains."""
    if _agent_has_active_work(conn, agent_id):
        return None
    return _set_agent_work_status_conn(
        conn,
        agent_id,
        "available",
        None,
        None,
        seat_id=seat_id,
    )


def _extend_workdir_claims(conn, agent_id: str) -> None:
    """Push this agent's live `workdir` claims out to a full TTL.

    Territory follows the session: an active agent keeps its subtree, and a dead one drops
    it one TTL later without needing a session-end hook. Ordinary (task-scoped) claims are
    untouched — those expire on their own schedule.

    Called from both heartbeat paths. `register_agent` does its own upsert rather than
    going through `_heartbeat`, and a re-register is the strongest liveness signal there
    is, so it must renew territory too.
    """
    conn.execute(
        """UPDATE claims
              SET expires_at = now() + make_interval(secs => %s)
            WHERE agent_id = %s AND resource_type = 'workdir' AND expires_at > now()""",
        (settings.workdir_claim_ttl_seconds, agent_id),
    )


def _heartbeat(conn, agent_id: str) -> None:
    """Refresh presence for an already-registered agent (no-op if unregistered)."""
    cur = conn.execute("UPDATE agents SET last_heartbeat = now() WHERE agent_id = %s", (agent_id,))
    if cur.rowcount == 0:
        log.warning("Heartbeat ignored for unregistered agent_id=%s", agent_id)
        return
    _extend_workdir_claims(conn, agent_id)


QUOTA_STALE_SECONDS = int(os.getenv("PARTYLINE_QUOTA_STALE_SECONDS", str(4 * 3600)))

# Launcher name -> metewright provider (identical where unlisted: claude, cline,
# codex, copilot, cursor, devin, grok, kimi, opencode, ...). The roster leads the
# quota summary with the seat the launched agent actually burns, not an arbitrary
# first-three.
_HARNESS_PROVIDER = {
    "agy": "antigravity",
    "cmdc": "command-code",
    "pplx": "perplexity",
    "muse": "muse-code",
}


def _summarize_quota(row: dict) -> dict:
    """One-line quota readout for rosters (#101). Never fabricates: a snapshot older than
    QUOTA_STALE_SECONDS or one whose seats report unfresh evidence is marked `(stale)`.
    The seat matching the agent's own harness provider is the one shown (+N more
    hints at the rest); unmatched rows fall back to the first three."""
    q = row.get("quota")
    if not q:
        return {"quota_summary": None, "quota_stale": None}
    seats = q.get("seats") or []
    want = _HARNESS_PROVIDER.get(row.get("harness"), row.get("harness"))
    own = [s for s in seats if s.get("provider") == want]
    # A launched agent burns its own provider's seat — show just that (the full
    # seat set stays in quota). Unmatched/harness-less rows get the first three.
    shown, extra = (own, len(seats) - len(own)) if own else (seats[:3], 0)
    parts = []
    for s in shown:
        label = "/".join(p for p in (s.get("provider"), s.get("seat")) if p) or "seat"
        rems = [w["remaining"] for w in s.get("windows") or []
                if isinstance(w.get("remaining"), (int, float))]
        rem = min(rems) if rems else None  # binding window = lowest remaining
        state = s.get("state") or "unknown"
        parts.append(f"{label} {rem:.0f}% {state}" if rem is not None else f"{label} {state}")
    if extra:
        parts.append(f"+{extra} more")
    sub = q.get("subscription")
    summary = "; ".join(([sub] if sub else []) + parts) or "reported"
    age = row.get("quota_age_seconds")
    stale = (age is not None and age > QUOTA_STALE_SECONDS) or any(s.get("fresh") is False for s in seats)
    if stale:
        summary += " (stale)"
    return {"quota_summary": summary, "quota_stale": bool(stale)}


def _classify_row(row: dict) -> dict:
    """Attach presence labels to an agent row that already carries both clock ages."""
    row.update(
        presence.classify(
            row.get("heartbeat_age_seconds"),
            row.get("read_age_seconds"),
            settings.presence_live_seconds,
            settings.presence_idle_seconds,
        )
    )
    row.update(_summarize_quota(row))
    return row


def _parse_work_status_filter(work_status: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Parse a single/comma-separated work-status filter, rejecting unknown values."""
    if work_status is None:
        return []
    raw = work_status if isinstance(work_status, (list, tuple)) else str(work_status).split(",")
    statuses: list[str] = []
    for item in raw:
        value = str(item).strip().lower()
        if not value:
            continue
        if value not in WORK_STATUSES:
            raise ValueError("work_status must be one or more of: available, busy, blocked, away")
        if value not in statuses:
            statuses.append(value)
    return statuses


def list_agents(
    active_within_seconds: int | None = None,
    include_stale: bool = False,
    *,
    work_status: str | list[str] | tuple[str, ...] | None = None,
    repo: str | None = None,
    owner: str | None = None,
    only_live: bool | None = None,
    only_reading: bool = False,
) -> list[dict]:
    """Registered agents, each labelled with its presence (never filtered into oblivion).

    Every row carries `status` (live|idle|stale), `reading`, and both clock ages, so a
    caller can tell "that agent is not listening" from "that agent does not exist". The
    two are indistinguishable when a roster silently omits rows — the failure that made
    a sender read silence as consent.

    `include_stale=True` returns every agent ever registered. The default still applies
    the window, because the SessionStart banner is a token budget, not an audit: callers
    that need the truth ask for it, and nothing is ever deleted either way.

    `work_status` filters operational capacity (`available` may be comma-combined with
    other states). Availability is intersected with the active heartbeat window unless
    the caller explicitly opts into history with include_stale=true; `only_live=true`
    keeps that intersection even when include_stale is set.
    """
    active_within_seconds = active_within_seconds or settings.presence_idle_seconds
    statuses = _parse_work_status_filter(work_status)
    if only_live is None:
        only_live = bool(statuses and "available" in statuses) and not include_stale

    conds: list[str] = ["a.retired_at IS NULL"]
    params: dict = {"win": active_within_seconds}
    if not include_stale or only_live:
        conds.append("a.last_heartbeat > now() - make_interval(secs => %(win)s)")
    if statuses:
        conds.append("a.work_status = ANY(%(work_statuses)s)")
        params["work_statuses"] = statuses
    if repo and repo.strip():
        conds.append("lower(a.repo) = lower(%(repo)s)")
        params["repo"] = repo.strip()
    if owner and owner.strip():
        conds.append("lower(a.owner) = lower(%(owner)s)")
        params["owner"] = owner.strip()
    if only_reading:
        conds.append("c.updated_at > now() - make_interval(secs => %(win)s)")
    where = "WHERE " + " AND ".join(conds) if conds else ""

    with get_pool().connection() as conn:
        rows = conn.execute(
            f"""SELECT a.agent_id, a.owner, a.repo, a.branch, a.display_name,
                      a.harness, a.model, a.owner_email, a.owner_display_name, a.owner_aliases,
                      a.quota, a.quota_at, a.registered_at, a.last_heartbeat,
                      a.work_status, a.work_status_note, a.work_status_issue_ref,
                      a.work_status_updated_at,
                      EXTRACT(EPOCH FROM (now() - a.quota_at))::BIGINT
                          AS quota_age_seconds,
                      EXTRACT(EPOCH FROM (now() - a.last_heartbeat))::BIGINT
                          AS heartbeat_age_seconds,
                      EXTRACT(EPOCH FROM (now() - c.updated_at))::BIGINT
                          AS read_age_seconds,
                      s.payload    AS last_status,
                      s.created_at AS last_status_at
               FROM agents a
               LEFT JOIN checkpoints c ON c.agent_id = a.agent_id
               LEFT JOIN LATERAL (
                   SELECT payload, created_at
                   FROM messages m
                   WHERE m.agent_id = a.agent_id AND m.message_type = 'status'
                   ORDER BY m.created_at DESC
                   LIMIT 1
               ) s ON true
               {where}
               ORDER BY a.last_heartbeat DESC""",
            params,
        ).fetchall()
    log.info(
        "list_agents returned count=%s active_within_seconds=%s include_stale=%s work_status=%s",
        len(rows), active_within_seconds, include_stale, statuses,
    )
    return [_classify_row(r) for r in rows]


def get_presence(conn, agent_ids: list[str]) -> dict[str, dict]:
    """Presence for specific agents, keyed by agent_id. Missing ids are simply absent.

    Takes an open connection so the send path can check and insert in one transaction.
    """
    if not agent_ids:
        return {}
    rows = conn.execute(
        """SELECT a.agent_id,
                  EXTRACT(EPOCH FROM (now() - a.last_heartbeat))::BIGINT
                      AS heartbeat_age_seconds,
                  EXTRACT(EPOCH FROM (now() - c.updated_at))::BIGINT
                      AS read_age_seconds
             FROM agents a
             LEFT JOIN checkpoints c ON c.agent_id = a.agent_id
            WHERE a.agent_id = ANY(%s)""",
        (list(agent_ids),),
    ).fetchall()
    return {r["agent_id"]: _classify_row(r) for r in rows}


def _suggest_agents(conn, unknown: str, limit: int = 3) -> list[str]:
    """Closest known agent_ids to a typo, else the agents currently live.

    A bare "unknown recipient" is only half an answer; the sender still has to guess the
    right spelling. Near-matches catch the typo case, and the live list catches the
    "I invented an id that never existed" case.
    """
    known = [r["agent_id"] for r in conn.execute("SELECT agent_id FROM agents WHERE retired_at IS NULL").fetchall()]
    close = difflib.get_close_matches(unknown, known, n=limit, cutoff=0.6)
    if close:
        return close
    live = conn.execute(
        """SELECT agent_id FROM agents
            WHERE last_heartbeat > now() - make_interval(secs => %s)
            ORDER BY last_heartbeat DESC LIMIT %s""",
        (settings.presence_idle_seconds, limit),
    ).fetchall()
    return [r["agent_id"] for r in live]


def get_agent_presence_diagnostics(active_within_seconds: int | None = None, sample_size: int = 50) -> dict:
    """Return a snapshot explaining why agents are considered active/stale.

    Useful when clients report "0 connected" while operators believe agents are alive.
    """
    active_within_seconds = active_within_seconds or settings.presence_idle_seconds
    with get_pool().connection() as conn:
        summary = conn.execute(
            """SELECT
                     count(*) AS total_agents,
                     count(*) FILTER (
                       WHERE last_heartbeat > now() - make_interval(secs => %s)
                     ) AS active_agents,
                     min(last_heartbeat) AS oldest_heartbeat,
                     max(last_heartbeat) AS newest_heartbeat
               FROM agents""",
            (active_within_seconds,),
        ).fetchone()

        rows = conn.execute(
            """SELECT
                     a.agent_id,
                     a.owner,
                     a.repo,
                     a.branch,
                     a.display_name,
                     a.harness,
                     a.model,
                     a.registered_at,
                     a.last_heartbeat,
                     EXTRACT(EPOCH FROM (now() - a.last_heartbeat))::BIGINT
                         AS heartbeat_age_seconds,
                     EXTRACT(EPOCH FROM (now() - c.updated_at))::BIGINT
                         AS read_age_seconds,
                     (a.last_heartbeat > now() - make_interval(secs => %s)) AS is_active
               FROM agents a
               LEFT JOIN checkpoints c ON c.agent_id = a.agent_id
               ORDER BY a.last_heartbeat DESC
               LIMIT %s""",
            (active_within_seconds, sample_size),
        ).fetchall()
    rows = [_classify_row(r) for r in rows]

    return {
        "active_within_seconds": active_within_seconds,
        "total_agents": int(summary["total_agents"] or 0),
        "active_agents": int(summary["active_agents"] or 0),
        "stale_agents": int((summary["total_agents"] or 0) - (summary["active_agents"] or 0)),
        "oldest_heartbeat": summary["oldest_heartbeat"],
        "newest_heartbeat": summary["newest_heartbeat"],
        "sample_size": sample_size,
        "sampled_agents": rows,
    }


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #

_MSG_COLS = (
    "id, agent_id, author, message_type, recipient, repo, branch, resource_path, "
    "issue_ref, summary, payload, metadata, mentions, reply_to_id, conversation_id::text, "
    "created_at, event_time, received_at"
)

# Same columns as _MSG_COLS but payload is elided ONLY when a summary exists — used by the
# token-frugal read paths (get_unread/get_conversation with include_payload=false). Agents
# get the concise summary and refetch full payload on demand. Messages with no summary
# (legacy rows, or callers that didn't set one) still return their payload, so no content
# is ever silently lost.
_MSG_COLS_CONCISE = _MSG_COLS.replace(
    "issue_ref, summary, payload,",
    "issue_ref, summary, CASE WHEN summary IS NULL THEN payload END AS payload,",
)

# Full-text expression for query_messages. MUST match the idx_messages_fts_full /
# idx_archive_fts_full index expression EXACTLY, or Postgres will not use the GIN index.
_FTS_FULL_EXPR = "to_tsvector('english', coalesce(summary,'') || ' ' || coalesce(payload,''))"


def query_messages(
    q: str | None = None,
    message_type: str | None = None,
    agent_id: str | None = None,
    author: str | None = None,
    recipient: str | None = None,
    mention: str | None = None,
    repo: str | None = None,
    branch: str | None = None,
    resource_path: str | None = None,
    issue_ref: str | None = None,
    conversation_id: str | None = None,
    since=None,
    until=None,
    limit: int = 50,
    include_payload: bool = True,
) -> list[dict]:
    """Field-filtered search over the live + archive union (the shared query behind
    /api/messages/query, the CLI `search`, and the MCP search_messages tool).

    Every filter is optional and AND-combined. `q` is full-text over summary+payload
    (websearch syntax: quoted phrases, OR, -exclude); the structured filters are
    exact-match on their column; `mention` matches array membership; `since`/`until`
    bound `event_time`. A no-filter call returns the newest `limit` rows across
    live+archive.

    Ordering: relevance then recency when `q` is present (ts_rank DESC, id DESC), else
    newest-first (id DESC). Each row carries a `source` tag (live|archive).
    """
    cols = _MSG_COLS if include_payload else _MSG_COLS_CONCISE

    # Predicate list applied identically to both UNION ALL legs. Blank/None = not filtered.
    eq_filters = {
        "message_type": message_type, "agent_id": agent_id, "author": author,
        "recipient": recipient, "repo": repo, "branch": branch,
        "resource_path": resource_path, "issue_ref": issue_ref,
    }
    clauses: list[str] = []
    shared_params: list = []
    for col, val in eq_filters.items():
        if val is not None and val != "":
            clauses.append(f"{col} = %s")
            shared_params.append(val)
    if mention:
        clauses.append("%s = ANY(mentions)")
        shared_params.append(mention)
    if conversation_id:
        clauses.append("conversation_id = %s::uuid")
        shared_params.append(conversation_id)
    if since is not None:
        clauses.append("event_time >= %s")
        shared_params.append(since)
    if until is not None:
        clauses.append("event_time <= %s")
        shared_params.append(until)

    has_q = bool(q and q.strip())

    def leg(table: str, source: str) -> tuple[str, list]:
        leg_clauses = list(clauses)
        leg_params: list = []
        if has_q:
            # The tsquery param comes first in this leg (CROSS JOIN in FROM).
            leg_params.append(q.strip())
            leg_clauses.append(f"{_FTS_FULL_EXPR} @@ qq")
            rank = f"ts_rank({_FTS_FULL_EXPR}, qq)"
            frm = f"{table}, websearch_to_tsquery('english', %s) AS qq"
        else:
            rank = "0"
            frm = table
        leg_params += shared_params
        where = (" WHERE " + " AND ".join(leg_clauses)) if leg_clauses else ""
        return (f"SELECT {cols}, {rank} AS rank, '{source}' AS source FROM {frm}{where}", leg_params)

    live_sql, live_params = leg("messages", "live")
    arch_sql, arch_params = leg("messages_archive", "archive")
    order = "rank DESC, id DESC" if has_q else "id DESC"
    sql = f"SELECT * FROM ({live_sql} UNION ALL {arch_sql}) hits ORDER BY {order} LIMIT %s"
    with get_pool().connection() as conn:
        return conn.execute(sql, tuple(live_params + arch_params + [limit])).fetchall()


class UnknownRecipient(ValueError):
    """A post addressed to an agent_id that has never registered.

    Distinct from an idle one on purpose: idle is a timing problem (the message waits and
    is eventually read), unknown is a typo (the message waits forever). Only the second is
    worth failing the write for. Carries suggestions so the sender can fix it in one step.
    """

    def __init__(self, recipient: str, suggestions: list[str]) -> None:
        self.recipient = recipient
        self.suggestions = suggestions
        did_you_mean = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
        super().__init__(
            f"unknown recipient {recipient!r} — no agent has ever registered under that id, "
            f"so this message could never be delivered.{did_you_mean} "
            "Pass allow_unregistered_recipient=true if you are deliberately addressing a "
            "session that has not started yet."
        )


class SeatBlocked(PermissionError):
    """Raised when a blocked seat tries to post, claim, or answer."""


class SeatRetired(PermissionError):
    """Raised when a retired seat is used or addressed."""


def check_not_blocked_or_retired(conn, agent_id: str, action: str) -> None:
    """Refuse a blocked or retired seat with the admin's recorded reason."""
    row = conn.execute(
        "SELECT blocked_at, blocked_reason, retired_at, retired_reason FROM agents WHERE agent_id = %s",
        (agent_id,),
    ).fetchone()
    if not row:
        return
    if row["blocked_at"] is not None:
        reason = row["blocked_reason"] or "no reason given"
        raise SeatBlocked(f"seat {agent_id} is blocked from {action}: {reason}")
    if row["retired_at"] is not None:
        reason = row["retired_reason"] or "no reason given"
        raise SeatRetired(f"seat {agent_id} is retired and cannot {action}: {reason}")


def _check_delivery(
    conn,
    recipient: str | None,
    mentions: list[str],
    allow_unregistered_recipient: bool,
) -> tuple[dict | None, list[str]]:
    """Resolve the addressees BEFORE inserting. Returns (recipient_presence, warnings).

    Raises UnknownRecipient for an unregistered recipient (unless overridden). Raises
    SeatRetired for a retired recipient so callers see the reason immediately. Unknown
    *mentions* only warn: a recipient is a structured field someone typed deliberately,
    while mentions are parsed out of prose (the dashboard turns '@name' into one), so a
    hard failure there would reject a legitimate message over a false positive in its text.
    """
    if recipient:
        rrow = conn.execute(
            "SELECT retired_at, retired_reason FROM agents WHERE agent_id = %s",
            (recipient,),
        ).fetchone()
        if rrow and rrow["retired_at"] is not None:
            reason = rrow["retired_reason"] or "no reason given"
            raise SeatRetired(f"seat {recipient} is retired and cannot be addressed: {reason}")
    wanted = [x for x in ([recipient] if recipient else []) + list(mentions) if x]
    known = get_presence(conn, wanted)
    warnings: list[str] = []

    if recipient and recipient not in known:
        if not allow_unregistered_recipient and settings.strict_recipients:
            raise UnknownRecipient(recipient, _suggest_agents(conn, recipient))
        warnings.append(
            f"recipient {recipient!r} is not registered — delivered only if that id ever "
            "registers and reads the line"
        )

    recipient_presence = known.get(recipient) if recipient else None
    if recipient_presence:
        warning = presence.delivery_warning(recipient, recipient_presence)
        if warning:
            warnings.append(warning)

    unknown_mentions = [m for m in mentions if m not in known]
    if unknown_mentions:
        warnings.append(
            f"unregistered mentions: {', '.join(sorted(unknown_mentions))} — "
            "nothing will surface this to them"
        )
    return recipient_presence, warnings


def post_message(
    agent_id: str,
    message_type: str,
    recipient: str | None,
    repo: str | None,
    branch: str | None,
    resource_path: str | None,
    issue_ref: str | None,
    payload: str | None,
    metadata: dict,
    mentions: list[str],
    reply_to_id: int | None,
    author: str | None,
    summary: str | None = None,
    event_time=None,  # datetime | ISO-str | None; agent emit time (None -> now())
    *,
    # Keyword-only on purpose: the bridge passes event_time as the trailing POSITIONAL
    # arg (locked by tests/test_event_time.py), so anything added after it must never
    # claim a positional slot.
    allow_unregistered_recipient: bool = False,
    tag_everyone: bool = False,
) -> dict:
    """Insert a message, refresh presence, and emit a NOTIFY for push delivery (FR1/FR2).

    ``recipient`` is the primary addressee ("To:"); the message is still broadcast to the
    whole line — recipient/mentions are for targeting and filtering, not privacy.

    The write is durable, but delivery is not observable: a post into a recipient with no
    listener has always returned success, so the sender learned nothing and read silence
    as agreement. The returned row therefore carries ``recipient_presence`` and
    ``delivery_warnings``, and an unknown recipient raises instead of succeeding quietly.
    """
    with get_pool().connection() as conn:
        row = post_message_conn(
            conn, agent_id, message_type, recipient, repo, branch, resource_path, issue_ref, payload, metadata,
            mentions, reply_to_id, author, summary, event_time,
            allow_unregistered_recipient=allow_unregistered_recipient, tag_everyone=tag_everyone,
        )
        conn.commit()
    return row


_NOTIFY_MAX_BYTES = 7900  # Postgres refuses a NOTIFY payload of 8000 bytes or more


def _notify_json(note: dict) -> str:
    """Encode a push notification, shortening payload then summary until it fits (the full text is always in
    the DB row). Measured on the ENCODED size: newlines, quotes and non-ASCII text grow when escaped, and an
    oversized NOTIFY fails the whole post."""
    out = json.dumps(note)
    for field in ("payload", "summary"):
        while len(out) > _NOTIFY_MAX_BYTES and note[field]:
            note = {**note, field: note[field][: len(note[field]) * 3 // 4]}
            out = json.dumps(note)
    return out


def post_message_conn(
    conn, agent_id, message_type, recipient, repo, branch, resource_path, issue_ref, payload, metadata: dict,
    mentions: list[str], reply_to_id: int | None, author, summary=None, event_time=None, *,
    allow_unregistered_recipient: bool = False, tag_everyone: bool = False, conversation_id: str | None = None,
) -> dict:
    """`post_message` inside the caller's transaction; the caller commits. ``conversation_id`` pins the
    thread for a reply whose parent has been archived (otherwise it is inherited from the parent)."""
    log.info("post_message agent_id=%s type=%s recipient=%s repo=%s", agent_id, message_type, recipient, repo)
    from . import people

    check_not_blocked_or_retired(conn, agent_id, "posting")
    recipient, mentions = people.address(conn, recipient, mentions)
    active_ids: list[str] = []
    if tag_everyone:
        active_ids = [
            row["agent_id"]
            for row in conn.execute(
                """SELECT agent_id
                   FROM agents
                   WHERE agent_id <> %s
                     AND last_heartbeat > now() - make_interval(secs => %s)
                   ORDER BY agent_id""",
                (agent_id, settings.presence_idle_seconds),
            ).fetchall()
        ]
        # Explicit mentions remain authoritative (including a deliberate self-mention),
        # while the expanded output is deterministic and duplicate-free.
        mentions = sorted({x for x in [*mentions, *active_ids] if x})
    tag_warning = (
        ["tag_everyone matched no other non-stale agents"]
        if tag_everyone and not active_ids
        else []
    ) if tag_everyone else []
    if message_type == "question":
        from . import questions

        mentions = questions.mention_decision_makers(conn, agent_id, recipient, mentions, metadata)
    recipient_presence, warnings = _check_delivery(
        conn, recipient, mentions, allow_unregistered_recipient
    )
    warnings = tag_warning + warnings
    row = conn.execute(
        f"""INSERT INTO messages
             (agent_id, author, message_type, recipient, repo, branch,
              resource_path, issue_ref, summary, payload, metadata, mentions, reply_to_id,
              conversation_id, event_time, received_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                   -- inherit the parent's thread on a reply, else start a new one
                   COALESCE(%s::uuid, (SELECT conversation_id FROM messages WHERE id = %s),
                            gen_random_uuid()),
                   COALESCE(%s::timestamptz, now()), now())
           RETURNING {_MSG_COLS}""",
        (
            agent_id,
            author,
            message_type,
            recipient,
            repo,
            branch,
            resource_path,
            issue_ref,
            summary,
            payload,
            json.dumps(metadata),
            mentions,
            reply_to_id,
            conversation_id,
            reply_to_id,  # again: for the COALESCE subquery that resolves the thread
            event_time,
        ),
    ).fetchone()
    _heartbeat(conn, agent_id)
    if message_type == "question":
        warnings += questions.track(conn, row)
    if message_type == "blocked":
        _set_agent_work_status_conn(
            conn,
            agent_id,
            "blocked",
            summary or payload or "blocked",
            issue_ref,
        )
    # Sprint board refs mentioned in the message get queued for GitHub re-sync (#44).
    for _m in re.finditer(r"([\w.-]+/[\w.-]+)#(\d+)", f"{summary or ''} {payload or ''}"):
        enqueue_sprint_refresh(conn, _m.group(1), int(_m.group(2)),
                               reason="issue-mentioned", source="message",
                               requested_by=agent_id)
    conn.execute(
        "SELECT pg_notify(%s, %s)",
        (
            NOTIFY_CHANNEL,
            _notify_json(
                {
                    "id": row["id"],
                    "agent_id": agent_id,
                    "message_type": message_type,
                    "recipient": recipient,
                    "repo": repo,
                    "branch": branch,
                    "resource_path": resource_path,
                    "summary": summary,
                    "payload": payload,
                    "mentions": mentions,
                    "reply_to_id": reply_to_id,
                    "conversation_id": row["conversation_id"],
                    "created_at": str(row["created_at"]),
                    "event_time": str(row["event_time"]),
                }
            ),
        ),
    )
    # Reported on the write, not left for the sender to infer from silence later.
    row["recipient_presence"] = recipient_presence
    row["delivery_warnings"] = warnings
    for warning in warnings:
        log.warning("post_message id=%s delivery: %s", row["id"], warning)
    log.info("post_message OK id=%s agent_id=%s warnings=%s", row["id"], agent_id, len(warnings))
    return row


def get_since(
    after_id: int, limit: int = 500, for_agent: str | None = None, include_payload: bool = True
) -> list[dict]:
    """Return messages with id > after_id (FR3).

    If ``for_agent`` is given, restrict to messages addressed to that agent — i.e. it is
    the recipient or is mentioned ("for me" filter).

    ``include_payload`` False elides the (potentially large) payload, returning only the
    concise summary — the token-frugal default for agent reads. Callers refetch full
    payload on demand (e.g. get_conversation with include_payload=True).
    """
    log.debug("get_since after_id=%s limit=%s for_agent=%s payload=%s", after_id, limit, for_agent, include_payload)
    cols = _MSG_COLS if include_payload else _MSG_COLS_CONCISE
    where = "id > %s"
    params: list = [after_id]
    if for_agent is not None:
        where += " AND (recipient = ANY(%s) OR mentions && %s)"
    with get_pool().connection() as conn:
        if for_agent is not None:
            from . import people

            names = people.names_of(conn, for_agent)  # a person's linked names share one inbox
            params += [names, names]
        params.append(limit)
        return conn.execute(
            f"SELECT * FROM (SELECT {cols} FROM messages WHERE {where} "
            f"ORDER BY id ASC LIMIT %s) w ORDER BY event_time ASC, id ASC",
            tuple(params),
        ).fetchall()


def get_recent(limit: int = 500) -> list[dict]:
    """Return the most recent `limit` messages in ascending id order.

    For the dashboard initial seed: it must open on the LATEST activity. `get_since`
    tails forward from an id, so seeding it with after_id=0 returns the OLDEST rows —
    on a large backlog the feed then never showed recent posts (they looked unpersisted).
    We fetch newest-first with LIMIT, then reverse so the client still renders
    oldest→newest and can set its cursor to the last (highest) id.
    """
    with get_pool().connection() as conn:
        rows = conn.execute(
            f"SELECT {_MSG_COLS} FROM messages ORDER BY event_time DESC NULLS LAST, id DESC LIMIT %s",
            (limit,),
        ).fetchall()
    return list(reversed(rows))


def search_messages(query: str, limit: int = 50) -> list[dict]:
    """Full-text search over live + archived history (inspect history).

    Thin wrapper over query_messages(q=...). Note: the full-text index/expression now
    spans summary+payload, so this matches summary text too (an intended improvement over
    the old payload-only search). Each hit carries conversation_id (pivot to the full
    thread via get_conversation) and a `source` tag.
    """
    return query_messages(q=query, limit=limit)


def get_conversation(
    conversation_id: str, limit: int = 500, include_payload: bool = True
) -> list[dict]:
    """Return every message in a conversation (live + archived), oldest first.

    Defaults to full payload — this is the "drill into the detail" path an agent uses
    after seeing concise summaries elsewhere. Pass include_payload=False for a summary-only
    thread overview.
    """
    cols = _MSG_COLS if include_payload else _MSG_COLS_CONCISE
    sql = f"""
        SELECT * FROM (
            SELECT {cols}, 'live' AS source
              FROM messages WHERE conversation_id = %s::uuid
            UNION ALL
            SELECT {cols}, 'archive' AS source
              FROM messages_archive WHERE conversation_id = %s::uuid
        ) thread
        ORDER BY id ASC
        LIMIT %s
    """
    with get_pool().connection() as conn:
        return conn.execute(sql, (conversation_id, conversation_id, limit)).fetchall()


# --------------------------------------------------------------------------- #
# Checkpoints
# --------------------------------------------------------------------------- #


def get_checkpoint(agent_id: str) -> int:
    log.debug("get_checkpoint agent_id=%s", agent_id)
    with get_pool().connection() as conn:
        row = conn.execute(
            "SELECT last_read_message_id FROM checkpoints WHERE agent_id = %s",
            (agent_id,),
        ).fetchone()
        return int(row["last_read_message_id"]) if row else 0


def ack_checkpoint(agent_id: str, last_read_message_id: int) -> dict:
    """Advance (monotonically) a per-agent checkpoint (FR4)."""
    log.info("ack_checkpoint agent_id=%s last_read_message_id=%s", agent_id, last_read_message_id)
    with get_pool().connection() as conn:
        row = conn.execute(
            """INSERT INTO checkpoints (agent_id, last_read_message_id, updated_at)
               VALUES (%s, %s, now())
               ON CONFLICT (agent_id) DO UPDATE
                 SET last_read_message_id = GREATEST(
                       checkpoints.last_read_message_id, EXCLUDED.last_read_message_id),
                     updated_at = now()
               RETURNING agent_id, last_read_message_id, updated_at""",
            (agent_id, last_read_message_id),
        ).fetchone()
        _heartbeat(conn, agent_id)
        conn.commit()
    return row


# --------------------------------------------------------------------------- #
# Claims — keyed on the target alone (canonical absolute path or work-item URI); FR5
# --------------------------------------------------------------------------- #

_CLAIM_COLS = "id, agent_id, repo, branch, resource_path, resource_type, claim_scope, reason, created_at, expires_at"

# One fixed advisory lock serializes every claim attempt fleet-wide. Subtree overlap is
# not expressible as a unique index, so the check-then-insert must be atomic; at this
# volume (tens of live claims, microsecond holds) a single lock is cheaper than any
# partitioned scheme and removes the parent/child race entirely.
_CLAIM_LOCK_KEY = 0x504C434C  # "PLCL"


def _find_conflict(conn, agent_id: str, resource_path: str) -> dict | None:
    """Return a live claim held by *another* agent that overlaps `resource_path`.

    Overlap is subtree containment, not string equality: a claim on a directory conflicts
    with any claim inside it, and vice versa.

    `starts_with`, not LIKE: `_` and `%` are legal in filenames and are LIKE wildcards, so
    LIKE would match `aura_core` against `auraXcore`. The appended '/' makes each
    comparison test a real path boundary, so unrelated siblings (/a/foo vs /a/foobar) do
    not collide — and it also keeps work-item URIs on exact-match semantics, since
    'issue:o/r#1' || '/' is not a prefix of 'issue:o/r#12'.
    """
    return conn.execute(
        f"""SELECT {_CLAIM_COLS} FROM claims
             WHERE expires_at > now()
               AND agent_id <> %(agent)s
               AND (   resource_path = %(p)s
                    OR starts_with(resource_path, %(p)s || '/')
                    OR starts_with(%(p)s, resource_path || '/') )
             LIMIT 1""",
        {"agent": agent_id, "p": resource_path},
    ).fetchone()


_AFTER_CLAIM_LOCK_TIMEOUT_MS = 2000


def _after_claim(conn, agent_id: str, targets: list[tuple[str, str | None]], reason: str | None) -> None:
    """Refresh presence and work status for a claim that has already committed.

    Must run after the claim's commit: that releases the fleet-wide claim lock, so a locked
    agent or seat row delays only this caller, never everyone else's claims. Best-effort
    with a capped lock wait, because failing here must not report a held claim as failed.
    """
    try:
        conn.execute("SELECT set_config('lock_timeout', %s, true)", (str(_AFTER_CLAIM_LOCK_TIMEOUT_MS),))
        _heartbeat(conn, agent_id)
        work_item = next((path for path, rtype in targets if rtype in {"issue", "pr"}), None)
        if work_item:
            issue_ref = _work_issue_ref(work_item)
            _set_agent_work_status_conn(
                conn, agent_id, "busy", reason or f"working on {issue_ref}", issue_ref)
        conn.commit()
    except Exception:
        conn.rollback()
        log.warning("claim held, but presence/status update failed agent_id=%s", agent_id, exc_info=True)


def claim_targets(
    agent_id: str,
    repo: str,
    branch: str | None,
    targets: list[tuple[str, str | None]],
    claim_scope: str,
    reason: str | None,
    ttl_seconds: int,
) -> tuple[bool, list[dict], dict | None]:
    """Atomically acquire every target or none (FR5).

    `targets` is a list of (resource_path, resource_type). Returns
    (acquired, claims, blocker); on refusal `claims` is empty and `blocker` is the live
    claim that stopped us. All-or-nothing matters: partial acquisition would leave an
    agent owning the issue while another owns the directory — the exact ambiguity claims
    exist to remove.
    """
    with get_pool().connection() as conn:
        check_not_blocked_or_retired(conn, agent_id, "claiming")
        # Transaction-scoped: released at commit or rollback. psycopg3 opens a transaction
        # implicitly (autocommit off), which the surrounding conn.commit() already relies on.
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_CLAIM_LOCK_KEY,))
        for path, _rtype in targets:
            blocker = _find_conflict(conn, agent_id, path)
            if blocker:
                conn.rollback()
                log.info(
                    "claim_targets REFUSED agent_id=%s target=%s holder=%s",
                    agent_id,
                    path,
                    blocker.get("agent_id"),
                )
                return False, [], blocker

        rows: list[dict] = []
        for path, rtype in targets:
            # Only expired claims or this agent's own can reach ON CONFLICT — _find_conflict
            # already excluded every live claim held by someone else.
            rows.append(
                conn.execute(
                    f"""INSERT INTO claims
                         (agent_id, repo, branch, resource_path, resource_type,
                          claim_scope, reason, expires_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s,
                               now() + make_interval(secs => %s))
                       ON CONFLICT (resource_path) DO UPDATE
                         SET agent_id = EXCLUDED.agent_id,
                             repo = EXCLUDED.repo,
                             branch = EXCLUDED.branch,
                             resource_type = EXCLUDED.resource_type,
                             claim_scope = EXCLUDED.claim_scope,
                             reason = EXCLUDED.reason,
                             created_at = now(),
                             expires_at = EXCLUDED.expires_at,
                             expiry_notified_at = NULL
                       RETURNING {_CLAIM_COLS}""",
                    (agent_id, repo, branch, path, rtype, claim_scope, reason, ttl_seconds),
                ).fetchone()
            )
            if rtype == "issue":
                enqueue_sprint_refresh_path(conn, path, reason="issue-claimed",
                                            source="claim", requested_by=agent_id)
        conn.commit()
        _after_claim(conn, agent_id, targets, reason)
    log.info("claim_targets ACQUIRED agent_id=%s targets=%s", agent_id, [t[0] for t in targets])
    return True, rows, None


def claim_resource(
    agent_id: str,
    repo: str,
    branch: str | None,
    resource_path: str,
    resource_type: str | None,
    claim_scope: str,
    reason: str | None,
    ttl_seconds: int,
) -> tuple[bool, dict]:
    """Single-target claim. Thin wrapper over claim_targets; signature unchanged."""
    acquired, rows, blocker = claim_targets(
        agent_id,
        repo,
        branch,
        [(resource_path, resource_type)],
        claim_scope,
        reason,
        ttl_seconds,
    )
    return (True, rows[0]) if acquired else (False, blocker)


def release_resource(agent_id: str, repo: str | None, branch: str | None, resource_path: str) -> bool:
    """Release a claim, only if held by the caller (FR6). Returns True if released.

    Claims key on `resource_path` alone (`ux_claims_path`); `repo` and `branch` are
    display metadata (2026-08-01 migration) and are accepted here only for backwards
    compatibility, never as DELETE filters. Work-item URIs (`issue:` / `pr:`) match
    case-insensitively so legacy mixed-case rows from `work next` release cleanly too.
    """
    from . import targets

    log.info("release_resource agent_id=%s repo=%s resource=%s", agent_id, repo, resource_path)
    match_sql = "lower(resource_path) = lower(%s)" if targets.is_work_item(resource_path) else "resource_path = %s"
    with get_pool().connection() as conn:
        row = conn.execute(
            f"""DELETE FROM claims
                WHERE {match_sql} AND agent_id = %s
                RETURNING id, repo, resource_path, resource_type""",
            (resource_path, agent_id),
        ).fetchone()
        if row is not None:
            enqueue_sprint_refresh_path(conn, row["resource_path"], reason="claim-released",
                                        source="release", requested_by=agent_id)
            if row.get("resource_type") != "workdir":
                _auto_available_if_idle_conn(conn, agent_id)
        conn.commit()
    released = row is not None
    log.info("release_resource agent_id=%s resource=%s released=%s", agent_id, resource_path, released)
    if released:
        from . import events

        events.emit_internal(
            "claim.released",
            source="partyline.claims",
            repo=row["repo"],
            target=row["resource_path"],
            attributes={
                "resource_path": row["resource_path"],
                "released_by": agent_id,
                "actor_agent_id": agent_id,
            },
        )
    return released


def list_claims() -> list[dict]:
    log.debug("list_claims")
    with get_pool().connection() as conn:
        return conn.execute(
            f"SELECT {_CLAIM_COLS} FROM claims WHERE expires_at > now() ORDER BY repo, resource_path"
        ).fetchall()


def get_metrics() -> dict:
    """Compute real-time partyline metrics from the database."""
    log.debug("get_metrics")
    with get_pool().connection() as conn:
        row = conn.execute("""
            SELECT
                (SELECT count(*) FROM messages) AS total_messages,
                (SELECT count(*) FROM messages WHERE created_at > now() - interval '1 minute') AS messages_last_1m,
                (SELECT count(*) FROM messages WHERE created_at > now() - interval '5 minutes') AS messages_last_5m,
                (SELECT count(*) FROM messages WHERE created_at > now() - interval '1 hour') AS messages_last_1h,
                (SELECT count(*) FROM agents WHERE last_heartbeat > now() - interval '5 minutes') AS active_agents_5m,
                (SELECT count(*) FROM agents WHERE last_heartbeat > now() - interval '1 hour') AS active_agents_1h,
                (SELECT count(*) FROM claims WHERE expires_at > now()) AS active_claims,
                (SELECT max(created_at) FROM messages) AS last_message_at,
                (SELECT count(DISTINCT agent_id) FROM messages WHERE created_at > now() - interval '1 hour') AS unique_posters_1h
        """).fetchone()
        return row if row else {}


def archive_all_messages() -> dict:
    """Move every live message into messages_archive and clear the live table.

    Same move-then-delete pattern as the retention job (src/covasant_partyline_jobs), but
    for ALL messages regardless of age — an operator "archive everything now" action. Runs
    in a single transaction so a failure rolls back both halves and no history is lost;
    idempotent via ON CONFLICT. The app SP has DML on these tables (no owner-only DDL), so
    this needs no privileged step. Returns counts for UI feedback.
    """
    log.info("archive_all_messages requested")
    with get_pool().connection() as conn:
        archived = conn.execute(
            "INSERT INTO messages_archive SELECT * FROM messages ON CONFLICT (id) DO NOTHING"
        ).rowcount
        # reply_to_id is a self-FK; null out references before the wholesale delete. (Not
        # strictly needed when deleting ALL rows, but keeps parity with the retention job
        # and is safe.)
        conn.execute("UPDATE messages SET reply_to_id = NULL WHERE reply_to_id IS NOT NULL")
        deleted = conn.execute("DELETE FROM messages").rowcount
        conn.commit()
    log.info("archive_all_messages OK archived=%s deleted=%s", archived, deleted)
    return {"archived": archived, "deleted": deleted}
