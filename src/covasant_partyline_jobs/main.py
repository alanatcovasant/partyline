"""Partyline retention job — archives then prunes old messages in Lakebase Postgres.

History is preserved by MOVING old rows to partyline.messages_archive in the same
transaction as the prune, so the OLTP `messages` table stays small while the archive
survives — queryable from Unity Catalog via the registered `partyline_pg` catalog.
(PRD §7.10 prefers Native Lakehouse Sync (wal2delta -> Delta SCD2); its API is not
yet exposed in this workspace, so this is the automated interim. Swap when it ships.)

Connection: unlike the app (which gets PG* auto-injected by its bound database
resource), a job gets nothing injected. So we resolve everything from the autoscale
endpoint via the SDK: host from the endpoint, user = the job's run-as identity,
password = a freshly minted Lakebase database credential. The run-as identity must
have access to the `partyline` schema (the project owner does).

Set PARTYLINE_PG_CONNINFO to bypass the SDK entirely (local testing).

Set PARTYLINE_DB_AUTH (password, lakebase or gcp-iam) to use the service's own connection
settings (PGHOST, PGUSER, PGDATABASE, ...) and credential provider (app/dbauth.py). This is
how the Cloud Run retention job runs (#127). It needs the app package importable, so run it
from the app image or with the app on PYTHONPATH. Explicit selection only, never inferred.
"""

import argparse
import logging
import os

import psycopg
from psycopg import sql

logger = logging.getLogger(__name__)

DEFAULT_ENDPOINT = "projects/partyline/branches/production/endpoints/primary"
SCHEMA = "partyline"  # must match APP_SCHEMA in the app (app/db.py)
APPLICATION_NAME = "partyline.retention"


def _seam_conninfo() -> tuple[str, dict]:
    """Connection settings and login password from the service's credential seam (#127)."""
    from app import dbauth  # the same provider the service uses
    from app.config import resolve_db_auth, validate_postgres

    env = os.environ
    validate_postgres(env, resolve_db_auth(env))
    conninfo = (
        f"host={env['PGHOST']} port={env.get('PGPORT') or '5432'} "
        f"dbname={env['PGDATABASE']} user={env['PGUSER']} "
        f"sslmode={env.get('PGSSLMODE') or 'require'} connect_timeout=10 "
        f"application_name={APPLICATION_NAME}"
    )
    return conninfo, {"password": dbauth.login_password()}


def _shared_columns(cur) -> list[str]:
    """Columns to archive, named explicitly.

    A positional ``SELECT *`` copy would silently mis-map values if the two tables ever
    diverged in column order. So the archive is written by name, and the job refuses to run
    when the archive lacks a live column.
    """
    cur.execute(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name IN ('messages', 'messages_archive')",
        (SCHEMA,),
    )
    live: set[str] = set()
    archive: set[str] = set()
    for table, column in cur.fetchall():
        (live if table == "messages" else archive).add(column)
    missing = sorted(live - archive)
    if missing:
        raise RuntimeError(f"{SCHEMA}.messages_archive is missing columns {missing}; refusing to archive")
    return sorted(live & archive)


def _conninfo(endpoint_name: str) -> tuple[str, dict]:
    """Resolve (conninfo, kwargs) for psycopg.connect."""
    override = os.environ.get("PARTYLINE_PG_CONNINFO")
    if override:
        return override, {}

    if os.environ.get("PARTYLINE_DB_AUTH"):
        return _seam_conninfo()

    from databricks.sdk import WorkspaceClient

    w = WorkspaceClient(product="partyline", product_version="0.0.0")
    endpoint = w.postgres.get_endpoint(name=endpoint_name)
    host = endpoint.status.hosts.host
    user = w.current_user.me().user_name
    token = w.postgres.generate_database_credential(endpoint=endpoint_name).token
    conninfo = (
        f"host={host} port=5432 dbname=databricks_postgres "
        f"user={user} sslmode=require application_name=partyline.retention"
    )
    return conninfo, {"password": token}


def main():
    parser = argparse.ArgumentParser(description="Partyline message retention job")
    parser.add_argument(
        "--retention-days",
        type=int,
        default=int(os.environ.get("PARTYLINE_RETENTION_DAYS", "30")),
        help="Delete messages older than this many days (default: 30)",
    )
    parser.add_argument(
        "--endpoint-name",
        default=os.environ.get("ENDPOINT_NAME", DEFAULT_ENDPOINT),
        help="Autoscale Lakebase endpoint resource name",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print count of rows that would be deleted without deleting",
    )
    args = parser.parse_args()

    conninfo, kwargs = _conninfo(args.endpoint_name)
    with psycopg.connect(conninfo, **kwargs) as conn:
        with conn.cursor() as cur:
            cur.execute("SHOW application_name")
            logger.info("Retention connected: application_name=%s", cur.fetchone()[0])
            if args.dry_run:
                cur.execute(
                    f"SELECT count(*) FROM {SCHEMA}.messages "
                    "WHERE created_at < now() - make_interval(days => %s)",
                    (args.retention_days,),
                )
                count = cur.fetchone()[0]
                logger.info("Dry run: %d messages older than %d days", count, args.retention_days)
                print(f"Would delete {count} messages older than {args.retention_days} days")
            else:
                # Archive first — same transaction as the prune, so a failure rolls
                # back both and no history is ever lost. Idempotent on re-run
                # (ON CONFLICT skips rows already archived).
                columns = sql.SQL(", ").join(sql.Identifier(c) for c in _shared_columns(cur))
                # Only the column list is composed. SCHEMA is a constant, so the statement keeps
                # its literal "partyline.messages" text.
                cur.execute(
                    sql.SQL(
                        f"INSERT INTO {SCHEMA}.messages_archive ({{cols}}) "
                        f"SELECT {{cols}} FROM {SCHEMA}.messages "
                        "WHERE created_at < now() - make_interval(days => %s) "
                        "ON CONFLICT (id) DO NOTHING"
                    ).format(cols=columns),
                    (args.retention_days,),
                )
                archived = cur.rowcount
                # reply_to_id is a self-FK: detach surviving replies that point at rows
                # about to be pruned, or the DELETE would fail once threads span the
                # boundary. (Archived rows keep their original reply_to_id.)
                cur.execute(
                    f"UPDATE {SCHEMA}.messages SET reply_to_id = NULL "
                    f"WHERE reply_to_id IN (SELECT id FROM {SCHEMA}.messages "
                    "WHERE created_at < now() - make_interval(days => %s))",
                    (args.retention_days,),
                )
                cur.execute(
                    f"DELETE FROM {SCHEMA}.messages "
                    "WHERE created_at < now() - make_interval(days => %s)",
                    (args.retention_days,),
                )
                deleted = cur.rowcount
                conn.commit()
                logger.info(
                    "Archived %d and deleted %d messages older than %d days",
                    archived, deleted, args.retention_days,
                )
                print(
                    f"Archived {archived} and deleted {deleted} messages "
                    f"older than {args.retention_days} days"
                )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        from app.redact import install as install_log_redaction
    except ImportError:
        # Without the app package the job's own logs still carry no secrets (it logs counts
        # and identities only), so this is defence in depth, not a precondition.
        logger.warning("log redaction unavailable: app package not importable")
    else:
        install_log_redaction()
    main()
