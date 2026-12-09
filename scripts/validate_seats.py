#!/usr/bin/env python3
"""Deployed validation for #54 — seat tracking.

Usage: python scripts/validate_seats.py <databricks-profile> [app-url]

Positive: POST /api/seats upserts; GET /api/seats?issue= filters to it; journal
records the change; a claim carrying seat_id updates the seat context.
Negative: unknown seat_id -> 404.
All checks print PASS/FAIL; exits non-zero on any failure. Uses a scratch seat id.
"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

URL = "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com"
SEAT = "zz_validate_seat_1"
AGENT = "validate_seats_1"
ISSUE = "zz/validator#9003"
failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failed
    failed += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def get_token(profile: str) -> str | None:
    try:
        return json.loads(subprocess.run(["databricks", "auth", "token", "-p", profile],
                                         stdin=subprocess.DEVNULL, capture_output=True,
                                         text=True, check=True).stdout)["access_token"]
    except Exception:
        return os.environ.get("PARTYLINE_TOKEN")


def req(method: str, path: str, token: str | None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(f"{URL}/{path.lstrip('/')}", data=data, method=method)
    if token:
        r.add_header("Authorization", f"Bearer {token}")
    if data:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {"error": str(e)}


def main() -> int:
    token = get_token(PROFILE)

    # Positive: upsert a seat with a work context.
    st, r = req("POST", "/api/seats", token, {
        "seat_id": SEAT, "agent_id": AGENT, "repo": "zz/validator", "branch": "main",
        "issue_ref": ISSUE, "status": "working", "summary": "validator seat"})
    check("seat upsert returns row", st == 200 and r.get("seat_id") == SEAT,
          f"status={st}")

    # Positive: it's queryable by issue and by agent.
    st, rows = req("GET", f"/api/seats?issue={urllib.parse.quote(ISSUE)}", token)
    check("list seats filtered by issue", st == 200 and any(s["seat_id"] == SEAT for s in rows),
          f"n={len(rows) if isinstance(rows, list) else '?'}")
    st, rows = req("GET", f"/api/seats?agent={AGENT}", token)
    check("list seats filtered by agent", st == 200 and any(s["seat_id"] == SEAT for s in rows),
          f"n={len(rows) if isinstance(rows, list) else '?'}")

    # Positive: context switch journals the change.
    st, _ = req("POST", "/api/seats", token, {
        "seat_id": SEAT, "agent_id": AGENT, "issue_ref": "zz/validator#9004",
        "status": "working"})
    st, j = req("GET", f"/api/seats/{SEAT}/journal", token)
    check("journal records started + switched",
          st == 200 and len(j) >= 2 and {e["action"] for e in j} >= {"started", "switched"},
          f"actions={[e['action'] for e in j] if isinstance(j, list) else '?'}")

    # Positive: a sprint event carrying seat_id updates the seat context.
    st, _ = req("POST", "/api/sprint/997/events", token, {
        "issue_number": 9005, "repo": "zz/validator", "event_type": "claimed",
        "agent_id": AGENT, "seat_id": SEAT})
    st, row = req("GET", f"/api/seats/{SEAT}", token)
    check("sprint event updates seat context",
          st == 200 and row.get("issue_ref") == "zz/validator#9005",
          f"issue_ref={row.get('issue_ref')}")

    # Negative: unknown seat 404s.
    st, _ = req("GET", "/api/seats/zz_no_such_seat", token)
    check("unknown seat returns 404", st == 404, f"status={st}")

    print(f"\n{'FAILED' if failed else 'ALL PASSED'} ({failed} failures)")
    return 1 if failed else 0


PROFILE = sys.argv[1] if len(sys.argv) > 1 else "dev-eastus2"
if len(sys.argv) > 2:
    URL = sys.argv[2].rstrip("/")
if __name__ == "__main__":
    sys.exit(main())
