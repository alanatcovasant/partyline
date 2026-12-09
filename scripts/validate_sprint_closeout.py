#!/usr/bin/env python3
"""Deployed-app validator for #27 — sprint lifecycle: goals, retro, rollover, closeout.

Requirements: PARTYLINE_URL (or default app URL) + a Databricks OAuth token via
`databricks auth token -p dev-eastus2` (PARTYLINE_TOKEN honored if set).
Uses scratch sprints 998/999 for write cases; never touches sprint 18/19 boards.
"""
import json
import os
import subprocess
import sys
import urllib.request
import urllib.error

BASE = os.getenv(
    "PARTYLINE_URL",
    "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com",
).rstrip("/")
TOKEN = os.getenv("PARTYLINE_TOKEN")
if not TOKEN:
    out = subprocess.check_output(
        ["databricks", "auth", "token", "-p", "dev-eastus2"], text=True)
    TOKEN = json.loads(out)["access_token"]

FAILURES = []
RUN = os.getenv("V_RUN", str(int(__import__("time").time())))
GID = f"g_v27_{RUN}"


def req(method, path, body=None, expect=200):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method)
    r.add_header("Authorization", f"Bearer {TOKEN}")
    if data:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or "null")
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read() or "null")
        except Exception:
            payload = None
        return e.code, payload


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{' — ' + detail if detail and not cond else ''}")
    if not cond:
        FAILURES.append(name)


# Ensure scratch sprints exist
for n in (998, 999):
    req("POST", "/api/sprint", {"sprint_number": n, "title": f"Scratch {n}",
                                "status": "planned"})

# 1. Goal add (positive)
st, r = req("POST", "/api/sprint/998/goals",
            {"id": GID, "title": "validator goal", "owner": "validate_27",
             "linked_issues": []})
check("goal add returns 200", st == 200 and r.get("goal", {}).get("id") == GID, f"{st} {r}")

# 2. Goal add duplicate id (negative → 409)
st, _ = req("POST", "/api/sprint/998/goals",
            {"id": GID, "title": "dup"})
check("duplicate goal id rejected 409", st == 409, f"got {st}")

# 3. Goal update (positive)
st, r = req("PATCH", f"/api/sprint/998/goals/{GID}",
            {"status": "achieved", "outcome_note": "validator"})
check("goal update sets status", st == 200 and r.get("goal", {}).get("status") == "achieved",
      f"{st} {r}")

# 4. Goal update on missing goal (negative → 404)
st, _ = req("PATCH", "/api/sprint/998/goals/nope", {"status": "x"})
check("missing goal update 404", st == 404, f"got {st}")

# 5. Retro write + read (positive)
st, r = req("POST", "/api/sprint/998/retro",
            {"went_well": "validator run", "action_items": ["ship it"]})
check("retro set + read back", st == 200 and r.get("retro", {}).get("went_well") == "validator run",
      f"{st} {r}")
st, r = req("GET", "/api/sprint/998/retro")
check("retro GET exposes derived metrics", st == 200 and "derived" in r
      and "say_do_ratio" in r["derived"], f"{st}")

# 6. Rollover (positive): 999's open items → 998 as spillover
req("POST", "/api/sprint/999/seed", {"sprint_number": 999, "items": [
    {"repo": "zz/validator", "issue_number": 9201, "title": "carry me",
     "origin": "committed", "stage": "1d", "points": 1}]})
st, r = req("POST", "/api/sprint/999/rollover",
            {"to_sprint": 998, "activate": False})
check("rollover carries open items", st == 200 and r.get("carried", 0) >= 1, f"{st} {r}")
st, items = req("GET", "/api/sprint/998/items?limit=500")
carried = [i for i in (items or []) if i.get("issue_number") == 9201]
check("carried item has lineage", bool(carried)
      and carried[0].get("carried_from_sprint") == 999
      and (carried[0].get("carry_count") or 0) >= 1
      and carried[0].get("origin") == "spillover",
      f"{carried}")

# 7. Close (positive): freezes snapshot + sets status
st, r = req("POST", "/api/sprint/998/close")
check("close freezes closeout_snapshot", st == 200
      and r.get("sprint", {}).get("status") == "completed"
      and r.get("closeout_snapshot"), f"{st}")
check("snapshot has say_do_ratio", st == 200
      and "say_do_ratio" in (r.get("closeout_snapshot") or {}), f"{r}")

# 8. Close missing sprint (negative → 404)
st, _ = req("POST", "/api/sprint/424242/close")
check("close unknown sprint 404", st == 404, f"got {st}")

# 9. Summary exposes goal_progress
st, r = req("GET", "/api/sprint/998/summary")
gp = (r or {}).get("goal_progress") or []
check("summary carries goal_progress", st == 200
      and any(g.get("id") == GID for g in gp), f"{gp}")

print(f"\n{'ALL PASS' if not FAILURES else 'FAILURES: ' + ', '.join(FAILURES)}")
sys.exit(1 if FAILURES else 0)
