"""Post-deploy check: `work next --sprint` scopes pulls to a sprint board, and every pull is journaled.

    python scripts/validate_work_next_sprint.py [profile] [app-url]

Positive: a pull scoped to the test sprint hands out the enrolled issue even when a higher-priority
un-enrolled issue exists; the pull writes a `claimed` sprint event (setting the board owner) and a
`work.next` domain event; a re-pull resumes the item and is journaled as `resumed`.
Negative: a second seat scoped to the same sprint gets nothing (404); `sprint=0` resolves to the real
current sprint and returns 404 for un-enrolled work; both misses are journaled as `work.next`/`empty`.
Prints PASS/FAIL per case; exits non-zero on any failure.

Not validated live: unscoped pulls auto-enroll the item on the CURRENT sprint as `touched` — checking it
here would leave `zz/` junk on the real sprint board (sprint_items has no delete route); covered instead
by tests/test_workq.py::test_sprint_scoped_pull_is_journaled where cleanup is possible.

Runs on a throwaway `zz/workq-sprint` repo (purged first and last) and test sprint SPRINT (created
`completed` BEFORE any events so record_event's auto-create cannot make it `active` and hijack
`sprint current`). The sprint row is left completed, like the 999 fixture from validate_sprint_props.
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

PROFILE = sys.argv[1] if len(sys.argv) > 1 else "dev-eastus2"
URL = (sys.argv[2] if len(sys.argv) > 2 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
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
    out = subprocess.run(["databricks", "auth", "token", "-p", PROFILE], capture_output=True, text=True, check=True).stdout
    return json.loads(out)["access_token"]


TOKEN = token()


def call(method, path, body=None, auth=True):
    req = urllib.request.Request(URL + path, method=method, data=json.dumps(body).encode() if body is not None else None)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if auth and TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


REPO = "zz/workq-sprint"
SPRINT = 880  # far above real sprints; kept 'completed' so it never becomes `current`
a, b = "zz_wq_sprint_a", "zz_wq_sprint_b"
for ag in (a, b):
    call("POST", "/api/agents", {"agent_id": ag, "owner": "validate", "repo": "workq-sprint"})
call("DELETE", f"/api/queue?repo={REPO}")
# the sprint must exist as non-active BEFORE record_event runs, or its auto-create defaults to 'active'
s, r = call("POST", "/api/sprint", {"sprint_number": SPRINT, "title": "validate work next --sprint",
                                    "status": "completed"})
check("test sprint exists as completed", s in (200, 201, 409), f"{s} {r}")


def iss(n, labels=()):
    return {"number": n, "title": f"validate {n}", "labels": list(labels), "assignees": [],
            "state": "open", "created_at": "2026-11-01T00:00:00Z"}


s, r = call("POST", "/api/queue/sync", {"agent_id": a, "repo": REPO, "viewer": "me",
                                        "issues": [iss(1, ["P0", "sp-8"]), iss(2, ["P3", "sp-1"])]})
check("sync mirrors two issues", s == 200 and r["added"] == 2, f"{s} {r}")

s, r = call("POST", f"/api/sprint/{SPRINT}/events",
            {"issue_number": 2, "repo": REPO, "event_type": "planned", "agent_id": a,
             "payload": {"origin": "committed"}})
check("enrolling an issue writes it onto the sprint board", s == 200, f"{s} {r}")
s, r = call("GET", f"/api/sprint/{SPRINT}/items")
check("the board shows the enrolled item as committed",
      s == 200 and any(i["issue_number"] == 2 and i["origin"] == "committed" for i in r), f"{s} {r}")

s, g = call("POST", "/api/queue/next", {"agent_id": a, "queue": REPO, "sprint": SPRINT})
check("POSITIVE: a sprint-scoped pull hands out the enrolled item even though #1 (P0) outranks it globally",
      s == 200 and g["source_ref"] == f"{REPO}#2" and g["claimed_by"] == a, f"{s} {g}")

s, ev = call("GET", f"/api/sprint/{SPRINT}/events?issue_number=2")
check("the pull is journaled on the sprint ledger as `claimed`",
      s == 200 and any(e["event_type"] == "claimed" and e["agent_id"] == a for e in ev), f"{s} {ev}")
s, ev = call("GET", "/api/events?event_type=work.next")
check("the pull is journaled as a `work.next` domain event (result=claimed)",
      s == 200 and any(e["attributes"].get("result") == "claimed" and e["attributes"].get("agent_id") == a
                       and e["attributes"].get("sprint") == SPRINT for e in ev), f"{s} {ev}")

s, _ = call("POST", "/api/queue/next", {"agent_id": b, "queue": REPO, "sprint": SPRINT})
check("NEG: another seat scoped to the same sprint gets nothing (404)", s == 404, str(s))
s, ev = call("GET", "/api/events?event_type=work.next")
check("the miss is journaled too (result=empty)",
      s == 200 and any(e["attributes"].get("result") == "empty" and e["attributes"].get("agent_id") == b
                       for e in ev), f"{s} {ev}")

s, cur = call("GET", "/api/sprint/current")
check("the test sprint did not hijack `sprint current`", s == 200 and cur["sprint_number"] != SPRINT, f"{s} {cur}")
s, _ = call("POST", "/api/queue/next", {"agent_id": b, "queue": REPO, "sprint": 0})
check("NEG: `sprint=0` resolves to the current sprint — none of these issues is enrolled (404)", s == 404, str(s))

s, g = call("POST", "/api/queue/next", {"agent_id": a, "queue": REPO, "sprint": SPRINT})
check("POSITIVE: a re-pull resumes the held item and is journaled (result=resumed)",
      s == 200 and g["resumed"] is True and g["source_ref"].endswith("#2"), f"{s} {g}")
s, ev = call("GET", "/api/events?event_type=work.next")
check("the resume is journaled (result=resumed)",
      s == 200 and any(e["attributes"].get("result") == "resumed" and e["attributes"].get("agent_id") == a
                       for e in ev), f"{s} {ev}")

call("POST", "/api/queue/release", {"agent_id": a, "issue_ref": f"{REPO}#2"})
s, _ = call("DELETE", f"/api/queue?repo={REPO}")
check("cleanup: the test repo is purged", s == 200, str(s))

# The published client defaults `work next` to the current sprint (sprint:0 on the wire);
# `--all` is the opt-out. Inspect the hosted wheel rather than trusting the local install.
import zipfile
import io as _io


def fetch_raw(path):
    req = urllib.request.Request(f"{URL}{path}")
    if TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


s, body = fetch_raw("/partyline-client-latest.txt")
check("latest wheel pointer served", s == 200, str(s))
if s == 200:
    wheel_name = body.decode().strip()
    s, wheel = fetch_raw(f"/{wheel_name}")
    if s == 200:
        with zipfile.ZipFile(_io.BytesIO(wheel)) as z:
            src = z.read([n for n in z.namelist() if n.endswith("covasant_partyline/workq.py")][0]).decode()
        check("deployed client defaults `work next` to the current sprint",
              "const=0, default=0" in src, "argparse default")
        check("deployed client has the `--all` unscoped opt-out",
              '"--all"' in src and "any_scope" in src)
    else:
        check("deployed wheel inspectable", False, f"{s} {wheel[:80]}")

print(f"\n{sum(1 for _ in ()) or ''}{'ALL CHECKS PASSED' if not failed else f'{failed} CHECK(S) FAILED'}")
sys.exit(1 if failed else 0)
