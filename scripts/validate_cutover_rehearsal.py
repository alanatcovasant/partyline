#!/usr/bin/env python3
"""Rehearse the Lakebase -> Cloud SQL dump/restore path on a local copy (issue #130).

Synthetic data only. Nothing here reads Lakebase or any production database.

Steps:
  1. seed the source through the app's own API (agents and messages), so the sequences move
  2. freeze writes: stop the app, as the cutover does
  3. snapshot the source: row count and content checksum per table, plus sequence values
  4. pg_dump the partyline schema in custom format
  5. restore as a NON-superuser owner role into a scratch database, the way the Cloud SQL target
     will be restored. The restored objects must end up owned by that role.
  6. positive case: the copy matches the source exactly, checked as the owner role
  7. negative case: delete one row from the copy; the comparison must report a mismatch
  8. clean up the scratch database and role, and restart the app (checked; a failed restart is a FAIL)

Requires the compose stack up:  docker compose -p partyline-116 up -d --build
Env:
  DOCKER            docker CLI (default: docker). WSL + Docker Desktop:
                    DOCKER="/mnt/c/Program Files/Docker/Docker/resources/bin/docker.exe"
  COMPOSE_PROJECT   compose project name (default: partyline-116)
  APP_URL           app base URL (default: http://127.0.0.1:8000)
  SEED_MESSAGES     messages to post during seeding (default: 50)
  INTEROP_RETRIES   retries for the WSL->Docker interop failure (default: 10)

Prints one PASS/FAIL line per case and exits non-zero on any failure.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request

DOCKER = os.environ.get("DOCKER", "docker")
PROJECT = os.environ.get("COMPOSE_PROJECT", "partyline-116")
APP_URL = os.environ.get("APP_URL", "http://127.0.0.1:8000").rstrip("/")
SEED_MESSAGES = int(os.environ.get("SEED_MESSAGES", "50"))
RETRIES = int(os.environ.get("INTEROP_RETRIES", "10"))
SCHEMA = "partyline"
SCRATCH_DB = "partyline_rehearsal"
OWNER_ROLE = "rehearsal_owner"  # non-superuser, owns the scratch database, as on Cloud SQL
INTEROP_ERROR = b"UtilAcceptVsock"
ADMIN = "partyline"  # superuser of the compose database; used only for setup and cleanup

failures = 0


def case(name: str, ok: bool, detail: str = "") -> None:
    global failures
    if ok:
        print(f"PASS {name}")
    else:
        failures += 1
        print(f"FAIL {name}" + (f" -- {detail}" if detail else ""))


def compose(*args: str, stdin: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess:
    """Run a compose command. Retries only the WSL->Docker interop failure, which happens before the
    command starts, so a retry cannot run a query twice. Any other failure is raised if check is set."""
    proc = None
    for attempt in range(1, RETRIES + 1):
        proc = subprocess.run(
            [DOCKER, "compose", "-p", PROJECT, *args],
            input=stdin,
            capture_output=True,
        )
        if proc.returncode == 0:
            return proc
        if INTEROP_ERROR in proc.stderr and attempt < RETRIES:
            time.sleep(1.0 * attempt)
            continue
        break
    if check and proc is not None and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, proc.args, proc.stdout, proc.stderr)
    return proc


def psql(sql: str, db: str = "partyline", user: str = ADMIN) -> str:
    try:
        out = compose("exec", "-T", "postgres", "psql", "-U", user, "-d", db, "-tAc", sql)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"psql as {user} on {db} failed: {exc.stderr.decode(errors='replace').strip()[:300]}") from exc
    return out.stdout.decode().strip()


def post(path: str, body: dict) -> dict:
    req = urllib.request.Request(
        APP_URL + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode() or "{}")


def seed() -> None:
    for i in range(1, 4):
        post("/api/agents", {"agent_id": f"rehearsal_{i}", "owner": "rehearsal", "repo": "synthetic/rehearsal"})
    for n in range(SEED_MESSAGES):
        post(
            "/api/messages",
            {
                "agent_id": f"rehearsal_{(n % 3) + 1}",
                "message_type": "status",
                "summary": f"rehearsal message {n}",
            },
        )


def tables(db: str, user: str) -> list[str]:
    rows = psql(
        "select table_name from information_schema.tables "
        f"where table_schema = '{SCHEMA}' and table_type = 'BASE TABLE' order by 1",
        db,
        user,
    )
    return [r for r in rows.splitlines() if r]


def snapshot(db: str, user: str = ADMIN) -> dict:
    """One query per snapshot: row count and content checksum per table, then sequence values."""
    parts = []
    for t in tables(db, user):
        parts.append(
            f"select 'T|{t}|' || count(*) || '|' || coalesce(md5(string_agg(x::text, E'\\n' order by x::text)), 'empty') "
            f'from {SCHEMA}."{t}" x'
        )
    parts.append(
        f"select 'S|' || sequencename || '|' || coalesce(last_value::text, 'null') "
        f"from pg_sequences where schemaname = '{SCHEMA}'"
    )
    rows = psql(" union all ".join(parts), db, user)
    snap: dict = {"tables": {}, "sequences": {}}
    for line in rows.splitlines():
        kind, name, *rest = line.split("|")
        if kind == "T":
            count, digest = rest
            snap["tables"][name] = (int(count), digest)
        elif kind == "S":
            snap["sequences"][name] = rest[0]
    return snap


def diff(source: dict, copy: dict) -> list[str]:
    problems: list[str] = []
    for t in sorted(set(source["tables"]) | set(copy["tables"])):
        if source["tables"].get(t) != copy["tables"].get(t):
            problems.append(f"table {t}: source={source['tables'].get(t)} copy={copy['tables'].get(t)}")
    for s in sorted(set(source["sequences"]) | set(copy["sequences"])):
        if source["sequences"].get(s) != copy["sequences"].get(s):
            problems.append(f"sequence {s}: source={source['sequences'].get(s)} copy={copy['sequences'].get(s)}")
    return problems


def app_healthy(tries: int = 12) -> bool:
    import urllib.error

    for _ in range(tries):
        try:
            with urllib.request.urlopen(APP_URL + "/api/health", timeout=5) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(5)
    return False


def cleanup() -> None:
    try:
        psql(f"drop database if exists {SCRATCH_DB}")
        psql(f"drop role if exists {OWNER_ROLE}")
        case("scratch database and role removed", True)
    except RuntimeError as exc:
        case("scratch database and role removed", False, str(exc)[:200])


def main() -> int:
    # Preconditions: the source database must be reachable and hold the schema.
    try:
        if not psql(f"select 1 from information_schema.schemata where schema_name = '{SCHEMA}'"):
            print("FAIL precondition -- partyline schema not found on the source. Start the stack first.")
            return 2
    except RuntimeError as exc:
        print(f"FAIL precondition -- cannot reach the source database: {exc}")
        return 2

    seed()

    # Freeze writes, as the production cutover does. If the app cannot be stopped, stop here.
    try:
        compose("stop", "app")
    except subprocess.CalledProcessError as exc:
        print(f"FAIL precondition -- could not freeze writes (stop app): {exc.stderr.decode()[:200]}")
        return 2

    try:
        source = snapshot("partyline")
        case("source seeded with messages", int(source["tables"].get("messages", (0, ""))[0]) >= SEED_MESSAGES)

        dump = compose("exec", "-T", "postgres", "pg_dump", "-U", ADMIN, "-d", "partyline",
                       "-n", SCHEMA, "-Fc").stdout
        case("pg_dump produced a non-empty custom-format dump", len(dump) > 0)

        # The Cloud SQL target restores as a non-superuser that owns the database. Mirror that.
        psql(f"drop database if exists {SCRATCH_DB}")
        psql(f"drop role if exists {OWNER_ROLE}")
        psql(f"create role {OWNER_ROLE} login nosuperuser")
        psql(f"create database {SCRATCH_DB} owner {OWNER_ROLE}")

        restore = compose("exec", "-T", "postgres", "pg_restore", "-U", OWNER_ROLE, "-d", SCRATCH_DB,
                          "--no-owner", "--no-privileges", stdin=dump, check=False)
        case("pg_restore completed as a non-superuser owner", restore.returncode == 0,
             restore.stderr.decode(errors="replace")[:200])

        is_super = psql("select rolsuper from pg_roles where rolname = current_user", SCRATCH_DB, OWNER_ROLE)
        case("restore ran without superuser rights", is_super == "f", f"rolsuper={is_super}")

        not_owned = psql(
            "select count(*) from pg_class c join pg_namespace n on n.oid = c.relnamespace "
            f"where n.nspname = '{SCHEMA}' and c.relkind in ('r','S','v','m','i') "
            f"and pg_get_userbyid(c.relowner) <> '{OWNER_ROLE}'",
            SCRATCH_DB,
            OWNER_ROLE,
        )
        case("restored objects are owned by the app role", not_owned == "0", f"{not_owned} not owned by {OWNER_ROLE}")

        copy = snapshot(SCRATCH_DB, OWNER_ROLE)

        # Positive: an exact copy matches the source table by table and sequence by sequence.
        problems = diff(source, copy)
        case("copy matches source (rows, checksums, sequences)", not problems, "; ".join(problems[:3]))

        # Negative: remove one row from the copy, as the owner role. The comparison must report it.
        psql("delete from partyline.messages where id = (select max(id) from partyline.messages)",
             SCRATCH_DB, OWNER_ROLE)
        altered = snapshot(SCRATCH_DB, OWNER_ROLE)
        case("comparison catches a deleted row in the copy (negative)", bool(diff(source, altered)))
    except RuntimeError as exc:
        case("rehearsal steps completed", False, str(exc)[:300])
    finally:
        cleanup()
        try:
            compose("start", "app")
        except subprocess.CalledProcessError as exc:
            case("app restarted after the rehearsal", False, exc.stderr.decode(errors="replace")[:200])
        else:
            case("app restarted after the rehearsal", app_healthy())

    print("---")
    if failures == 0:
        print("RESULT: all cases PASS")
        return 0
    print(f"RESULT: {failures} case(s) FAIL")
    return 1


if __name__ == "__main__":
    sys.exit(main())
