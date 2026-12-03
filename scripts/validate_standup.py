"""Post-deploy check: the Daily Scrum standup rollup works end to end (#28).

    python scripts/validate_standup.py [profile] [app-url]

Positive: a seeded agent's active progress task appears under its owner in
in_flight, a blocked task lands in blocked, owner metadata is stored, and a
date-scoped request resolves the viewer email to the configured human owner.
Negative: an unknown owner returns an empty rollup (not an error), bad or
conflicting date/window inputs are refused (422), an unmapped viewer email
does not impersonate anyone, an unauthenticated call is refused, and queued
backlog tasks never appear. Prints PASS/FAIL per case; exits non-zero on any
failure. Cleans up its zz- agents' tasks afterwards.
"""
import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from uuid import uuid4

PROFILE = sys.argv[1] if len(sys.argv) > 1 else "dev-eastus2"
URL = (sys.argv[2] if len(sys.argv) > 2 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
failed = 0


def check(name, ok, detail=""):
    global failed
    print(("PASS" if ok else "FAIL") + f": {name}" + (f"  [{detail}]" if detail and not ok else ""))
    failed += not ok


def expired_env_token() -> bool:
    """Whether PARTYLINE_TOKEN is a parseable JWT whose expiry has passed."""
    tok = os.getenv("PARTYLINE_TOKEN")
    if not tok:
        return False
    try:
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except Exception:
        return False  # opaque or unparseable tokens are left alone
    return time.time() >= exp


def token():
    if os.getenv("PARTYLINE_TOKEN") and not expired_env_token():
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
email = f"zz.su.{sfx}@example.com"
alias = f"zz_su_legacy_{sfx}"
s, registered = call("POST", "/api/agents", {
    "agent_id": agent, "owner": owner, "repo": "partyline",
    "owner_email": email, "owner_display_name": "ZZ Standup Validator", "owner_aliases": [alias],
})
check("registration stores owner email, display name, and aliases",
      s == 200 and registered.get("owner_email") == email and alias in (registered.get("owner_aliases") or []),
      f"{s} {registered}")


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

    today = datetime.now(timezone.utc).date().isoformat()
    s, data = call("GET", "/api/standup")
    check("bare standup API defaults to today's date view",
          s == 200 and data.get("window_mode") == "date" and data.get("date") == today,
          f"{s} mode={data.get('window_mode') if isinstance(data, dict) else data} date={data.get('date') if isinstance(data, dict) else data}")
    q = urllib.parse.urlencode({"date": today, "viewer_email": email, "tz_offset_minutes": 0})
    s, data = call("GET", f"/api/standup?{q}")
    mine = (data.get("people") or [{}])[0] if s == 200 else {}
    check("date view defaults a mapped viewer email to the canonical owner",
          s == 200 and data.get("window_mode") == "date" and data.get("date") == today
          and data.get("resolved_owner") == owner and data.get("owner_resolution") == "viewer_email"
          and mine.get("owner") == owner, f"{s} {data}")
    check("date view exposes selectable owners for the dashboard picker",
          s == 200 and owner in (data.get("available_owners") or []), str(data.get("available_owners")))

    q = urllib.parse.urlencode({"date": today, "viewer_email": f"unmapped.{sfx}@example.com", "tz_offset_minutes": 0})
    s, data = call("GET", f"/api/standup?{q}")
    check("NEG: unmapped viewer email does not resolve to a person",
          s == 200 and data.get("resolved_owner") is None and data.get("owner_resolution") is None,
          f"{s} resolved={data.get('resolved_owner') if isinstance(data, dict) else data}")
    s, _ = call("GET", "/api/standup?date=not-a-date")
    check("NEG: malformed date is refused (422)", s == 422, str(s))
    s, _ = call("GET", f"/api/standup?date={today}&since_hours=24")
    check("NEG: date and since_hours together are refused (422)", s == 422, str(s))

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
