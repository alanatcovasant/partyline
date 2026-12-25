#!/usr/bin/env python3
"""Validate the retention job and log redaction on a copy (issue #127, ADR Decision 7).

Runs against the compose stack (docker compose -p partyline-116 up -d --build), using a scratch
database that is a schema copy of the live one. The live database is not written to, and no
production data is read. The job runs inside the app container from this repo's source, via stdin.

Cases:
  P1 positive  retention archives exactly the rows it prunes, and detaches the surviving reply
  P2 positive  the job connects through the credential seam (PARTYLINE_DB_AUTH) and runs as
               application_name=partyline.retention
  N1 negative  a wrong password through the seam is refused (no fallback login)
  N2 negative  a forced failure mid-transaction rolls back both the archive and the prune
  N3 positive  redaction keeps ordinary log text
  N4 negative  seeded secrets (URL password, key=value token, Bearer, Google, JWT-like) never
               reach the log output

Env: DOCKER (docker CLI; WSL + Docker Desktop: /mnt/c/Program Files/Docker/Docker/resources/bin/docker.exe),
     COMPOSE_PROJECT (default partyline-116), INTEROP_RETRIES (default 10).
The app image must be built from this branch (N4 imports app/redact.py from the image).
Prints one PASS/FAIL line per case; exits non-zero on any failure.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
JOB_SOURCE = (ROOT / "src" / "covasant_partyline_jobs" / "main.py").read_bytes()

DOCKER = os.environ.get("DOCKER", "docker")
PROJECT = os.environ.get("COMPOSE_PROJECT", "partyline-116")
RETRIES = int(os.environ.get("INTEROP_RETRIES", "10"))
INTEROP_ERROR = b"UtilAcceptVsock"
SCRATCH = "partyline_obs"
SCHEMA = "partyline"
ADMIN = "partyline"  # compose database superuser: setup and teardown only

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


def compose(*args: str, stdin: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess:
    """Run a compose command. Retries only the WSL->Docker interop failure, which happens before
    the command starts, so a retry cannot run a query or job twice."""
    proc = None
    for attempt in range(1, RETRIES + 1):
        proc = subprocess.run([DOCKER, "compose", "-p", PROJECT, *args], input=stdin, capture_output=True)
        if proc.returncode == 0 or INTEROP_ERROR not in proc.stderr or attempt == RETRIES:
            break
        time.sleep(1.0 * attempt)
    if check and proc is not None and proc.returncode != 0:
        raise RuntimeError(f"compose {' '.join(args[:2])} failed: {proc.stderr.decode(errors='replace')[:300]}")
    return proc


def psql(sql: str, db: str = SCRATCH, user: str = ADMIN) -> str:
    proc = compose("exec", "-T", "postgres", "psql", "-U", user, "-d", db, "-tAc", sql)
    return proc.stdout.decode().strip()


def run_job(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run the retention job in the app container. ``env`` is passed per exec, not stored."""
    flags: list[str] = []
    for key, value in (env or {}).items():
        flags += ["-e", f"{key}={value}"]
    return compose("exec", "-T", *flags, "app", "python", "-", *args, stdin=JOB_SOURCE, check=False)


def seed_old(count: int, label: str) -> None:
    values = ", ".join(
        f"('obs_{label}', 'status', 'old {label} {i}', 'payload', now() - interval '40 days')"
        for i in range(count)
    )
    psql(f"insert into {SCHEMA}.messages (agent_id, message_type, summary, payload, created_at) values {values}")


def setup_scratch() -> None:
    psql("drop database if exists partyline_obs", db="postgres")
    psql("create database partyline_obs", db="postgres")
    schema = compose("exec", "-T", "postgres", "pg_dump", "-U", ADMIN, "-d", "partyline",
                     "-n", SCHEMA, "-s").stdout
    compose("exec", "-T", "postgres", "psql", "-U", ADMIN, "-d", SCRATCH, "-v", "ON_ERROR_STOP=1", "-q",
            stdin=schema)
    # Old rows, plus one recent reply that points at an old row (exercises the detach step).
    seed_old(5, "a")
    psql(f"insert into {SCHEMA}.messages (agent_id, message_type, summary, payload, reply_to_id) "
         f"select 'obs_recent', 'status', 'recent reply', 'payload', min(id) from {SCHEMA}.messages")


def teardown_scratch() -> None:
    try:
        psql("drop database if exists partyline_obs", db="postgres")
        print("PASS scratch database removed")
    except RuntimeError as exc:
        global failures
        failures += 1
        print(f"FAIL scratch database removed -- {exc}")


SCRATCH_CONNINFO = "host=postgres dbname=partyline_obs user=partyline password=partyline sslmode=disable"
SEAM_ENV = {
    "PARTYLINE_DB_AUTH": "password",
    "PGHOST": "postgres",
    "PGPORT": "5432",
    "PGUSER": "partyline",
    "PGDATABASE": SCRATCH,
    "PGSSLMODE": "disable",
    "PARTYLINE_DB_ALLOW_INSECURE_NONLOOPBACK": "true",
}


def p1_archive_matches_prune() -> None:
    old_before = psql(f"select string_agg(id::text, ',' order by id) from {SCHEMA}.messages "
                      "where created_at < now() - interval '30 days'")
    proc = run_job(["--retention-days", "30"], env={"PARTYLINE_PG_CONNINFO": SCRATCH_CONNINFO})
    out = proc.stdout.decode() + proc.stderr.decode()
    ran = proc.returncode == 0 and "Archived 5 and deleted 5 messages" in out
    case("retention job archives and prunes the same 5 old rows", ran, out.strip()[-200:])

    archived = psql(f"select string_agg(id::text, ',' order by id) from {SCHEMA}.messages_archive")
    case("archive holds exactly the pruned rows (ids match)", archived == old_before,
         f"archive={archived!r} pruned={old_before!r}")
    reply = psql(f"select reply_to_id is null from {SCHEMA}.messages where summary = 'recent reply'")
    case("surviving reply that pointed at a pruned row is detached", reply == "t", f"reply_to_id null={reply!r}")


def p2_seam_and_application_name() -> None:
    proc = run_job(["--dry-run"], env=SEAM_ENV)
    out = proc.stdout.decode() + proc.stderr.decode()
    case("job connects through the credential seam", proc.returncode == 0 and "Would delete" in out,
         out.strip()[-200:])
    case("job runs as application_name=partyline.retention",
         "application_name=partyline.retention" in out, "log line missing")


def n1_wrong_password_refused() -> None:
    proc = run_job(["--dry-run"], env=dict(SEAM_ENV, PGPASSWORD="not-the-password"))
    out = (proc.stdout.decode() + proc.stderr.decode()).lower()
    case("a wrong password through the seam is refused (negative)",
         proc.returncode != 0 and ("password" in out or "authentication" in out),
         f"rc={proc.returncode}")


def n2_forced_failure_rolls_back() -> None:
    seed_old(3, "b")  # three more old rows that must NOT be archived or pruned
    before_archive = psql(f"select count(*) from {SCHEMA}.messages_archive")
    before_live = psql(f"select count(*) from {SCHEMA}.messages where created_at < now() - interval '30 days'")
    psql(f"create or replace function {SCHEMA}.obs_fail() returns trigger language plpgsql as "
         "$$ begin raise exception 'forced failure for rollback test'; end $$")
    psql(f"create trigger obs_fail before delete on {SCHEMA}.messages for each row "
         f"execute function {SCHEMA}.obs_fail()")
    try:
        proc = run_job(["--retention-days", "30"], env={"PARTYLINE_PG_CONNINFO": SCRATCH_CONNINFO})
        out = proc.stdout.decode() + proc.stderr.decode()
    finally:
        psql(f"drop trigger if exists obs_fail on {SCHEMA}.messages")
        psql(f"drop function if exists {SCHEMA}.obs_fail()")
    after_archive = psql(f"select count(*) from {SCHEMA}.messages_archive")
    after_live = psql(f"select count(*) from {SCHEMA}.messages where created_at < now() - interval '30 days'")
    case("forced mid-transaction failure exits non-zero (negative)",
         proc.returncode != 0 and "forced failure" in out, f"rc={proc.returncode}")
    case("failure rolls back the archive insert (archive unchanged)",
         after_archive == before_archive, f"before={before_archive} after={after_archive}")
    case("failure rolls back the prune (old rows still live)",
         after_live == before_live, f"before={before_live} after={after_live}")


REDACTION_SNIPPET = b"""
import logging, sys
logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(message)s")
from app.redact import install
install()
log = logging.getLogger("obs")
log.info("connecting postgresql://partyline:SEED_PW_1@db/partyline")
log.info("retry token=SEED_TOK_2 bearer Bearer SEED_BEARER_3xyz google ya29.SEED_G4")
log.info("archived 5 and deleted 5 messages older than 30 days")
"""
REDACTION_SECRETS = ("SEED_PW_1", "SEED_TOK_2", "SEED_BEARER_3xyz", "ya29.SEED_G4")


def n4_redaction() -> None:
    proc = compose("exec", "-T", "app", "python", "-", stdin=REDACTION_SNIPPET, check=False)
    out = proc.stdout.decode() + proc.stderr.decode()
    leaked = [s for s in REDACTION_SECRETS if s in out]
    case("seeded secrets never reach the log output (negative)", proc.returncode == 0 and not leaked,
         f"leaked={leaked} rc={proc.returncode}")
    case("ordinary log text survives redaction (positive)",
         "archived 5 and deleted 5 messages older than 30 days" in out and "[REDACTED]" in out,
         out.strip()[-200:])


def main() -> int:
    try:
        psql("select 1", db="postgres")
    except RuntimeError as exc:
        print(f"FAIL precondition -- compose stack not reachable: {exc}")
        return 2

    try:
        setup_scratch()
        p1_archive_matches_prune()
        p2_seam_and_application_name()
        n1_wrong_password_refused()
        n2_forced_failure_rolls_back()
    except RuntimeError as exc:
        global failures
        failures += 1
        print(f"FAIL setup or job step -- {exc}")
    finally:
        teardown_scratch()
    n4_redaction()

    print("---")
    if failures == 0:
        print(f"RESULT: all {cases_run} cases PASS")
        return 0
    print(f"RESULT: {failures} case(s) FAIL of {cases_run} run")
    return 1


if __name__ == "__main__":
    sys.exit(main())
