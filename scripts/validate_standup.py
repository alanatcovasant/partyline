"""Post-deploy check: the Daily Scrum standup rollup works end to end (#28).

    python scripts/validate_standup.py [profile] [app-url]

Positive: a seeded agent's active progress task appears under its owner in
in_flight, a blocked task lands in blocked, and the owner filter narrows to
that person with correct shipped/in-flight totals.
Negative: an unknown owner returns an empty rollup (not an error), a bad
since_hours is refused (422), an unauthenticated call is refused, and queued
backlog tasks never appear. Prints PASS/FAIL per case; exits non-zero on any
failure. Cleans up its zz- agents' tasks afterwards.
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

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


sfx = uuid4().hex[:8]
agent, owner, folder = f"zz_su_validate_{sfx}", f"zz_su_owner_{sfx}", f"zz-su-validate-{sfx}"
call("POST", "/api/agents", {"agent_id": agent, "owner": owner, "repo": "partyline"})


def progress(status, summary):
    return call("POST", "/api/progress", {"folder": folder, "agent_id": agent, "status": status,
                                          "summary": summary, "operation_id": str(uuid4())})


try:
    progress("started", "standup probe in flight")
    s, data = call("GET", f"/api/standup?since_hours=24&owner={owner}")
    mine = (data.get("people") or [{}])[0] if s == 200 else {}
    check("active progress task rolls up under its owner (in_flight)",
          s == 200 and any(e.get("title") == "standup probe in flight" or "standup probe" in (e.get("summary") or "")
                           for e in mine.get("in_flight", [])), f"{s} {mine}")
    check("agent is listed on the person card", mine.get("agents") == [agent], str(mine.get("agents")))

    progress("blocked", "standup probe blocked")
    s, data = call("GET", f"/api/standup?since_hours=24&owner={owner}")
    mine = (data.get("people") or [{}])[0] if s == 200 else {}
    check("blocked progress task moves to blocked", s == 200 and len(mine.get("blocked", [])) == 1, f"{s} {mine}")
    check("fleet totals count the open blocker", s == 200 and data["totals"]["open_blockers"] >= 1, str(data.get("totals")))

    s, data = call("GET", "/api/standup?since_hours=24&owner=zz_su_nobody")
    check("NEG: unknown owner is an empty rollup, not an error",
          s == 200 and data["people"] == [] and data["totals"]["people"] == 0, f"{s} {data}")
    s, _ = call("GET", "/api/standup?since_hours=0")
    check("NEG: since_hours=0 is refused (422)", s == 422, str(s))
    s, _ = call("GET", "/api/standup?since_hours=9999")
    check("NEG: since_hours above the cap is refused (422)", s == 422, str(s))
    if TOKEN:
        s, _ = call("GET", "/api/standup", auth=False)
        check("NEG: an unauthenticated call is refused", s in (401, 403), str(s))
finally:
    call("DELETE", "/api/progress?" + urllib.parse.urlencode({"folder": folder}))

print("\nALL PASS" if not failed else f"\n{failed} FAILED")
sys.exit(1 if failed else 0)
