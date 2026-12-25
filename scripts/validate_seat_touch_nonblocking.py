"""Post-deploy check: a locked seat row does not freeze the server (#134).

    python scripts/validate_seat_touch_nonblocking.py [profile] [app-url]

Requirements: a Databricks CLI profile with access to the Partyline app and its Lakebase
endpoint (default dev-eastus2). PARTYLINE_PG_CONNINFO overrides the database connection for
local testing. Takes well under a minute.

Holds a row lock on its own zz_ fixture seat for up to HOLD_SECS while that agent claims a
path, then again while it claims an issue. A server WITHOUT the fix stalls for that long
each time, so expect two short pauses on the line if it fails.

Positive: other requests and another agent's unrelated claim stay fast during the lock;
the locked agent's claim succeeds quickly; the seat updates normally once unlocked.
Negative: another agent's conflicting claim is still refused during the lock; an
unauthenticated claim is rejected (deployed app only).
Prints PASS/FAIL per case, exits non-zero on any failure, and removes its fixtures.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

PROFILE = sys.argv[1] if len(sys.argv) > 1 else "dev-eastus2"
URL = (sys.argv[2] if len(sys.argv) > 2 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
ENDPOINT = os.environ.get("ENDPOINT_NAME", "projects/partyline/branches/production/endpoints/primary")
LOCAL = URL.startswith(("http://localhost", "http://127."))
HOLD_SECS = 8.0
A, B = "zz_seat_lock_a", "zz_seat_lock_b"
REPO, PATH = "zz/seat-lock", "/zz/seat-lock-validate"
failed = 0


def check(name, ok, detail=""):
    global failed
    print(("PASS" if ok else "FAIL") + f": {name}" + (f"  [{detail}]" if detail else ""), flush=True)
    failed += not ok


def token():
    if LOCAL:
        return None
    if os.getenv("PARTYLINE_TOKEN"):
        return os.environ["PARTYLINE_TOKEN"]
    out = subprocess.run(["databricks", "auth", "token", "-p", PROFILE], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)["access_token"]


TOKEN = token()


def call(method, path, body=None, auth=True):
    """Return (status, parsed body, seconds)."""
    req = urllib.request.Request(URL + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if auth and TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            out = r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        out = e.code, e.read().decode(errors="replace")
    except OSError as e:
        out = 0, str(e)
    return *out, time.perf_counter() - started


def db_connect():
    import psycopg

    if os.environ.get("PARTYLINE_PG_CONNINFO"):
        conn = psycopg.connect(os.environ["PARTYLINE_PG_CONNINFO"], autocommit=True, connect_timeout=15)
    else:
        from databricks.sdk import WorkspaceClient

        w = WorkspaceClient(profile=PROFILE, product="partyline", product_version="0.0.0")
        host = w.postgres.get_endpoint(name=ENDPOINT).status.hosts.host
        conn = psycopg.connect(
            f"host={host} port=5432 dbname=databricks_postgres user={w.current_user.me().user_name} "
            "sslmode=require application_name=partyline.validation",
            password=w.postgres.generate_database_credential(endpoint=ENDPOINT).token,
            autocommit=True, connect_timeout=15)
    conn.execute("SET search_path TO partyline, public")
    return conn


def cleanup(conn):
    with conn.transaction():
        for table in ("claims", "seat_journal", "seats", "agents"):
            conn.execute(f"DELETE FROM {table} WHERE agent_id = ANY(%s)", ([A, B],))


def claim(agent, branch=None, auth=True):
    return call("POST", "/api/claims",
                {"agent_id": agent, "repo": REPO, "branch": branch, "resource_path": PATH}, auth)


def seat_branch(conn):
    return conn.execute("SELECT branch FROM seats WHERE seat_id = %s", (A,)).fetchone()


def while_seat_locked(locker, label, other_path, write):
    """Lock A's seat, start A's `write`, and check that nobody else is held up."""
    result = {}
    locker.execute("BEGIN")
    locker.execute("SELECT 1 FROM seats WHERE seat_id = %s FOR UPDATE", (A,))
    started = time.perf_counter()
    # A timer, not the main thread, ends the lock: on an unfixed server the main thread is
    # itself stuck in a request, and the live line must not stay frozen past HOLD_SECS.
    release = threading.Timer(HOLD_SECS, lambda: locker.execute("ROLLBACK"))
    release.start()
    t = threading.Thread(target=lambda: result.update(a=write()))
    t.start()
    time.sleep(0.7)  # let A's write reach the locked seat row
    s, _body, took = call("GET", "/api/health")
    check(f"POS: {label}: other requests answer normally", s == 200 and took < 3.0, f"{s} took={took:.2f}s")
    s, body, took = claim(B)
    check(f"NEG: {label}: a conflicting claim is refused promptly",
          s == 200 and body.get("acquired") is False and took < 3.0, f"{s} took={took:.2f}s")
    s, body, took = call("POST", "/api/claims", {"agent_id": B, "repo": REPO, "resource_path": other_path})
    check(f"POS: {label}: another agent's unrelated claim is not delayed",
          s == 200 and body.get("acquired") is True and took < 3.0, f"{s} took={took:.2f}s")
    t.join()
    within = time.perf_counter() - started < HOLD_SECS
    release.cancel()
    release.join()
    locker.execute("ROLLBACK")
    s, body, took = result["a"]
    check(f"POS: {label}: the locked agent's claim succeeds without waiting for the lock",
          within and s == 200 and body.get("acquired") is True, f"{s} took={took:.2f}s")


def main():
    conn, locker = db_connect(), db_connect()
    try:
        cleanup(conn)
        for agent in (A, B):
            s, body, _ = call("POST", "/api/agents", {"agent_id": agent, "owner": "zz-seat-lock", "repo": REPO})
            check(f"POS: fixture register {agent}", s == 200, "" if s == 200 else f"{s} {body}")
        s, body, _ = claim(A, "before")
        check("POS: unlocked claim updates the seat", s == 200 and seat_branch(conn) == ("before",),
              f"{s} seat={seat_branch(conn)}")

        # A path claim reaches the seat only through the post-write update (the event-loop
        # freeze); an issue claim also sets work status (the shared claim lock).
        while_seat_locked(locker, "path claim", PATH + "-other1", lambda: claim(A, "during"))
        while_seat_locked(locker, "issue claim", PATH + "-other2", lambda: call(
            "POST", "/api/claims/work-item",
            {"agent_id": A, "repo": REPO, "work_item": f"issue:{REPO}#1", "paths": [PATH]}))

        s, _body, _ = claim(A, "after")
        check("POS: the seat updates again once unlocked", s == 200 and seat_branch(conn) == ("after",),
              f"{s} seat={seat_branch(conn)}")
        if LOCAL:
            print("SKIP: NEG: unauthenticated claim (the local app has no auth proxy)")
        else:
            s, _body, _ = claim(B, auth=False)
            check("NEG: unauthenticated claim is rejected", s in (401, 403), str(s))
    finally:
        locker.close()
        cleanup(conn)
        left = conn.execute("SELECT count(*) FROM agents WHERE agent_id = ANY(%s)", ([A, B],)).fetchone()[0]
        check("POS: fixtures removed", left == 0, f"remaining={left}")
        conn.close()
    print("RESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
