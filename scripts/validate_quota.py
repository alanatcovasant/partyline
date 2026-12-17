"""Post-deploy check: per-agent AI-subscription quota snapshots (#101).

    python scripts/validate_quota.py [profile] [app-url]

Positive: PATCH .../quota stores a metewright-style snapshot; the agents list
exposes quota/quota_at and renders a server-side quota_summary; a stale seat is
flagged quota_stale instead of trusted; a manual subscription label renders as-is;
--clear semantics (quota=null) wipe the snapshot; the row survives a re-register.
Negative: an empty body is 422, an unknown agent is 404, an agent that never
reported shows quota_summary=null rather than a fabricated reading, and an
unauthenticated call is refused. Prints PASS/FAIL per case; exits non-zero on any
failure.

Uses two FIXED test agents (the line never deletes agents). Snapshots are
exercise-shaped — no real provider data leaves the client.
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
    out = subprocess.run(["databricks", "auth", "token", "-p", PROFILE],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)["access_token"]


TOKEN = token()


def call(method, path, body=None, auth=True):
    req = urllib.request.Request(URL + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if auth and TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


A, B = "zz_quota_validate_a", "zz_quota_validate_b"
for ag in (A, B):
    call("POST", "/api/agents", {"agent_id": ag, "owner": "validate", "repo": "quota-validate"})


def snap(seats, source="metewright", **kw):
    s = {"schema": "partyline.quota.v1", "source": source,
         "observed_at": "2026-12-16T22:00:00Z", "seats": seats}
    s.update(kw)
    return s


SEAT = {"provider": "claude", "account": "default", "seat": "primary",
        "state": "available", "fresh": True,
        "windows": [{"label": "five_hour", "unit": "percent", "remaining": 87.0,
                     "state": "available", "reset_at": "2026-12-17T03:00:00Z"}]}


def agent_row(agent_id):
    s, rows = call("GET", "/api/agents?include_stale=true")
    return (next((r for r in rows if r["agent_id"] == agent_id), None) if s == 200 else None)


# -- POS: store + summary ------------------------------------------------------------
s, body = call("PATCH", f"/api/agents/{A}/quota", {"quota": snap([SEAT])})
check("POS: PATCH /quota stores the snapshot", s == 200 and (body.get("quota") or {}).get("seats")
      and body.get("quota_at"), f"{s} {body}")

row = agent_row(A)
check("POS: agents list carries quota + summary",
      row and row.get("quota_summary") == "claude/primary 62% available" and row.get("quota_stale") is False,
      f"{row and {k: row.get(k) for k in ('quota_summary', 'quota_stale')}}")

# -- POS: stale evidence flagged, not trusted ---------------------------------------
stale_seat = {**SEAT, "fresh": False, "state": "unknown", "windows": []}
call("PATCH", f"/api/agents/{A}/quota", {"quota": snap([stale_seat])})
row = agent_row(A)
check("POS: stale seat is flagged, never rendered as current",
      row and row.get("quota_stale") is True and str(row.get("quota_summary") or "").endswith("(stale)"),
      f"{row and row.get('quota_summary')}")

# -- POS: manual label ---------------------------------------------------------------
call("PATCH", f"/api/agents/{A}/quota", {"quota": snap([], source="manual", subscription="Devin Pro")})
row = agent_row(A)
check("POS: manual subscription label renders verbatim",
      row and row.get("quota_summary") == "Devin Pro", f"{row and row.get('quota_summary')}")

# -- POS: clear -----------------------------------------------------------------------
s, body = call("PATCH", f"/api/agents/{A}/quota", {"quota": None})
check("POS: quota=null clears the snapshot",
      s == 200 and body.get("quota") is None and body.get("quota_at") is None, f"{s} {body}")

# -- POS: snapshot survives re-register ----------------------------------------------
call("PATCH", f"/api/agents/{A}/quota", {"quota": snap([SEAT])})
s, body = call("POST", "/api/agents",
               {"agent_id": A, "owner": "validate", "repo": "quota-validate", "branch": "develop"})
check("POS: re-register preserves the stored quota",
      s == 200 and (body.get("quota") or {}).get("seats"), f"{s} {body}")

# -- NEG --------------------------------------------------------------------------------
s, _ = call("PATCH", f"/api/agents/{A}/quota", {})
check("NEG: empty body is refused (422)", s == 422, str(s))

s, _ = call("PATCH", "/api/agents/zz_quota_never_registered/quota", {"quota": snap([SEAT])})
check("NEG: unknown agent is 404", s == 404, str(s))

row = agent_row(B)
check("NEG: no quota -> summary null, not fabricated",
      row and row.get("quota") is None and row.get("quota_summary") is None,
      f"{row and row.get('quota_summary')}")

s, _ = call("PATCH", f"/api/agents/{A}/quota", {"quota": snap([SEAT])}, auth=False)
check("NEG: unauthenticated PATCH is refused", s in (401, 403), str(s))

call("PATCH", f"/api/agents/{A}/quota", {"quota": None})  # leave the seat clean
print("RESULT: " + ("PASS" if failed == 0 else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
