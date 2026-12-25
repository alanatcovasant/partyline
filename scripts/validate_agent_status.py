"""Post-deploy check: queryable agent work-status indicator (#121).

    python scripts/validate_agent_status.py [profile] [app-url]

Requirements: Databricks CLI profile with access to the Partyline app and Lakebase
endpoint (default dev-eastus2). Direct Lakebase access is required because the stale
negative case must age a heartbeat and because the validator deletes its zz_ fixture
rows on exit. PARTYLINE_PG_CONNINFO may override the deployed Lakebase connection for
local testing; APP_NAME/ENDPOINT_NAME override deployed resource names.

Positive: PATCH round-trips all four work_status values with note/issue context;
available clears omitted stale context; seats.status is synchronized; roster filters
(work_status/repo/owner/only_reading) select the intended fixture; progress
start/block/done drive busy/blocked/available automatically; a blocked post drives
blocked; include_stale=true is the explicit history opt-in; and the composite
work-status index exists.
Negative: invalid enum is 422, unknown agent is 404, unauthenticated PATCH is refused,
and an agent marked available two days ago does not leak into the default available
query. Prints PASS/FAIL per case and exits non-zero on any failure.

The fixture agents are fixed names but are deleted before and after the run, unlike
ordinary line agents. Progress/seat/checkpoint/message rows belonging to them are
removed in the same cleanup transaction.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PROFILE = sys.argv[1] if len(sys.argv) > 1 else "dev-eastus2"
URL = (sys.argv[2] if len(sys.argv) > 2 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
ENDPOINT = os.environ.get("ENDPOINT_NAME",
                          "projects/partyline/branches/production/endpoints/primary")

failed = 0


def check(name, ok, detail=""):
    global failed
    print(("PASS" if ok else "FAIL") + f": {name}" + (f"  [{detail}]" if detail and not ok else ""))
    failed += not ok


def token():
    if os.getenv("PARTYLINE_TOKEN"):
        return os.environ["PARTYLINE_TOKEN"]
    if URL.startswith("http://localhost") or URL.startswith("http://127."):
        return None
    out = subprocess.run(
        ["databricks", "auth", "token", "-p", PROFILE],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(out)["access_token"]


TOKEN = token()


def call(method, path, body=None, auth=True):
    req = urllib.request.Request(
        URL + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
    )
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if auth and TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def query(params):
    return "/api/agents?" + urllib.parse.urlencode(params)


def db_connect():
    import psycopg

    override = os.environ.get("PARTYLINE_PG_CONNINFO")
    if override:
        conn = psycopg.connect(override, autocommit=True, connect_timeout=15)
    else:
        from databricks.sdk import WorkspaceClient

        w = WorkspaceClient(profile=PROFILE, product="partyline", product_version="0.0.0")
        ep = w.postgres.get_endpoint(name=ENDPOINT)
        host = ep.status.hosts.host
        me = w.current_user.me().user_name
        pg_token = w.postgres.generate_database_credential(endpoint=ENDPOINT).token
        conn = psycopg.connect(
            f"host={host} port=5432 dbname=databricks_postgres user={me} sslmode=require "
            "application_name=partyline.validation",
            password=pg_token,
            autocommit=True,
            connect_timeout=15,
        )
    conn.execute("SET search_path TO partyline, public")
    return conn


A = "zz_status_validate_a"
B = "zz_status_validate_b"
STALE = "zz_status_validate_stale"
AGENTS = (A, B, STALE)
OWNER = "zz-status-validate"
REPO = "zz/status-validate"
FOLDER = "zz-status-validate"
ISSUE = "alanatcovasant/partyline#121"


def cleanup(conn):
    ids = list(AGENTS)
    with conn.transaction():
        conn.execute("DELETE FROM claims WHERE agent_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM checkpoints WHERE agent_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM event_subscriptions WHERE agent_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM seat_journal WHERE agent_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM seats WHERE agent_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM progress_updates WHERE agent_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM progress_tasks WHERE agent_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM messages WHERE agent_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM owner_aliases WHERE source_agent_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM agents WHERE agent_id = ANY(%s)", (ids,))


def row(agent_id):
    s, rows = call("GET", "/api/agents?include_stale=true")
    if s != 200 or not isinstance(rows, list):
        return None
    return next((r for r in rows if r.get("agent_id") == agent_id), None)


def filtered(params):
    s, rows = call("GET", query(params))
    if s != 200 or not isinstance(rows, list):
        return []
    return [r.get("agent_id") for r in rows]


def main():
    conn = db_connect()
    cleanup(conn)  # remove leftovers from an aborted prior run before asserting anything
    try:
        for agent in AGENTS:
            s, body = call("POST", "/api/agents", {
                "agent_id": agent,
                "owner": OWNER,
                "repo": REPO,
                "branch": "validate",
                "harness": "validator",
            })
            check(f"POS: fixture register {agent}", s == 200, f"{s} {body}")

        # PATCH round-trip for every declared state. Keep the final state available so
        # later filter legs have a deterministic fixture.
        seat_expected = {"available": "idle", "busy": "working", "blocked": "blocked", "away": "idle"}
        roundtrip_ok = True
        details = []
        for state in ("available", "busy", "blocked", "away", "available"):
            s, body = call("PATCH", f"/api/agents/{A}/status", {
                "work_status": state,
                "note": f"validator {state}",
                "issue_ref": ISSUE,
            })
            roundtrip_ok = roundtrip_ok and s == 200 and body.get("work_status") == state
            details.append(f"{state}:{s}")
        check("POS: PATCH round-trips available/busy/blocked/away", roundtrip_ok, " ".join(details))

        s, seat = call("GET", f"/api/seats/{A}")
        check("POS: seats.status is synchronized with work_status",
              s == 200 and seat.get("status") == seat_expected["available"], f"{s} {seat}")

        s, body = call("PATCH", f"/api/agents/{A}/status", {"work_status": "available"})
        check("POS: omitted note/issue clear stale context",
              s == 200 and body.get("work_status_note") is None and body.get("work_status_issue_ref") is None,
              f"{s} {body}")

        call("PATCH", f"/api/agents/{B}/status", {"work_status": "blocked", "note": "fixture blocked"})
        ids = filtered({"work_status": "available", "repo": REPO, "owner": OWNER})
        check("POS: available+repo+owner filter selects only the available fixture",
              A in ids and B not in ids and STALE not in ids, str(ids))

        # Make B available too, then give only A a fresh read cursor: the reading filter
        # must be a second, independent intersection rather than a status alias.
        call("PATCH", f"/api/agents/{B}/status", {"work_status": "available"})
        s, _ = call("POST", "/api/checkpoints", {"agent_id": A, "last_read_message_id": 0})
        ids = filtered({
            "work_status": "available",
            "repo": REPO,
            "owner": OWNER,
            "only_reading": "true",
        })
        check("POS: only_reading intersects the read cursor with availability",
              s == 200 and A in ids and B not in ids and STALE not in ids, f"{s} {ids}")

        # Lifecycle: start -> busy with issue, block -> blocked with summary, done ->
        # available once no active task or work claim remains.
        s, body = call("POST", "/api/progress", {
            "folder": FOLDER,
            "agent_id": B,
            "status": "started",
            "summary": "validate automatic busy",
            "issue_ref": ISSUE,
        })
        r = row(B)
        check("POS: progress start auto-marks busy",
              s == 200 and r and r.get("work_status") == "busy" and r.get("work_status_issue_ref") == ISSUE,
              f"{s} {r}")

        s, body = call("POST", "/api/progress", {
            "folder": FOLDER,
            "agent_id": B,
            "status": "blocked",
            "summary": "validate automatic blocked",
            "issue_ref": ISSUE,
        })
        r = row(B)
        check("POS: progress block auto-marks blocked with the summary",
              s == 200 and r and r.get("work_status") == "blocked"
              and r.get("work_status_note") == "validate automatic blocked",
              f"{s} {r}")

        s, body = call("POST", "/api/progress", {
            "folder": FOLDER,
            "agent_id": B,
            "status": "done",
            "summary": "validation lifecycle complete",
        })
        r = row(B)
        check("POS: progress done auto-marks available when no work remains",
              s == 200 and r and r.get("work_status") == "available"
              and r.get("work_status_note") is None and r.get("work_status_issue_ref") is None,
              f"{s} {r}")

        s, body = call("POST", "/api/messages", {
            "agent_id": A,
            "message_type": "blocked",
            "summary": "validate blocked post",
            "payload": "zz validator fixture — safe to ignore/delete",
            "issue_ref": ISSUE,
        })
        r = row(A)
        check("POS: post --type blocked auto-marks blocked",
              s == 200 and r and r.get("work_status") == "blocked"
              and r.get("work_status_note") == "validate blocked post",
              f"{s} {r}")
        call("PATCH", f"/api/agents/{A}/status", {"work_status": "available"})

        # Stale intersection negative: age only the stale fixture, then compare default
        # history trimming against the explicit include_stale opt-in.
        call("PATCH", f"/api/agents/{STALE}/status", {"work_status": "available"})
        conn.execute(
            "UPDATE agents SET last_heartbeat = now() - interval '2 days' WHERE agent_id = %s",
            (STALE,),
        )
        base = {"work_status": "available", "repo": REPO, "owner": OWNER}
        ids = filtered(base)
        check("NEG: stale available agent is excluded by default",
              STALE not in ids and A in ids, str(ids))
        ids = filtered({**base, "include_stale": "true"})
        check("POS: include_stale=true is the explicit full-history opt-in",
              STALE in ids, str(ids))
        ids = filtered({**base, "include_stale": "true", "only_live": "true"})
        check("NEG: only_live=true keeps stale rows out even with include_stale",
              STALE not in ids, str(ids))

        # Input/authentication negatives.
        s, body = call("PATCH", f"/api/agents/{A}/status", {"work_status": "free"})
        check("NEG: invalid work_status enum is rejected with 422", s == 422, f"{s} {body}")
        s, body = call("PATCH", "/api/agents/zz_status_validate_missing/status", {"work_status": "available"})
        check("NEG: unknown agent is 404", s == 404, f"{s} {body}")
        s, body = call("PATCH", f"/api/agents/{A}/status", {"work_status": "away"}, auth=False)
        check("NEG: unauthenticated PATCH is refused", s in (401, 403), str(s))

        idx = conn.execute(
            "SELECT 1 FROM pg_indexes WHERE schemaname = 'partyline' AND indexname = 'idx_agents_work_status'"
        ).fetchone()
        check("POS: idx_agents_work_status exists for availability scans", idx is not None, repr(idx))

        # Cheap deployment sanity: the roster endpoint itself responds and the filter is
        # not accidentally being ignored wholesale. (Network latency is deliberately not
        # asserted as a sub-50ms database lookup proxy.)
        started = time.perf_counter()
        s, rows = call("GET", query({"work_status": "available", "repo": REPO, "owner": OWNER}))
        elapsed = (time.perf_counter() - started) * 1000
        check("POS: live filtered availability query returns successfully",
              s == 200 and isinstance(rows, list), f"{s} elapsed_ms={elapsed:.1f}")
    finally:
        cleanup(conn)
        remaining = conn.execute(
            "SELECT count(*) FROM agents WHERE agent_id = ANY(%s)", (list(AGENTS),)
        ).fetchone()[0]
        check("POS: zz fixture agents are cleaned up on exit", remaining == 0, f"remaining={remaining}")
        conn.close()

    print("RESULT: " + ("PASS" if failed == 0 else f"FAIL ({failed})"))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
