"""Post-deploy check: per-agent AI-subscription quota snapshots (#101).

    python scripts/validate_quota.py [profile] [app-url]

Positive: PATCH .../quota stores a metewright-style snapshot; the agents list
exposes quota/quota_at and renders a server-side quota_summary; a stale seat is
flagged quota_stale instead of trusted; a manual subscription label renders as-is;
--clear semantics (quota=null) wipe the snapshot; the row survives a re-register;
and `partyline register` auto-reports quota when METEWRIGHT_URL serves /v1/quotas;
the summary also shows only the seat matching the agent's own harness provider
(`+N more` hints at the rest of the host's seats); and a remote metewright
configured via user.json metewrightUrl+metewrightToken drives the same push
with a bearer header.
Negative: an empty body is 422, an unknown agent is 404, an agent that never
reported shows quota_summary=null rather than a fabricated reading, an
unauthenticated call is refused, a dead metewright endpoint degrades silently
(register succeeds, nothing pushed), and PARTYLINE_NO_QUOTA=1 opts out.
Prints PASS/FAIL per case; exits non-zero on any failure.

Uses two FIXED test agents (the line never deletes agents). Snapshots are
exercise-shaped — no real provider data leaves the client.
"""
import http.server
import importlib.util
import json
import os
import subprocess
import sys
import threading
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
      row and row.get("quota_summary") == "claude/primary 87% available" and row.get("quota_stale") is False,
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

# -- POS: summary leads with the agent's own harness provider ---------------------
call("POST", "/api/agents",
     {"agent_id": f"{B}_harness", "owner": "validate", "repo": "quota-validate", "harness": "devin"})
own = {**SEAT, "provider": "devin",
       "windows": [{"label": "PT5H", "unit": "percent", "remaining": 42.0,
                    "state": "constrained", "reset_at": None}]}
call("PATCH", f"/api/agents/{B}_harness/quota",
     {"quota": snap([{**SEAT, "provider": "claude"}, own, {**SEAT, "provider": "kimi"},
                     {**SEAT, "provider": "grok"}])})
row = agent_row(f"{B}_harness")
check("POS: summary shows only the seat matching the agent's harness",
      row and row.get("quota_summary") == "devin/primary 42% available; +3 more",
      f"{row and row.get('quota_summary')}")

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

# -- POS/NEG: launcher auto-report via the local metewright API ------------------
# Spawn the real `partyline register` with METEWRIGHT_URL aimed at a stub API: the
# launcher's fast path reads it and pushes at session start; a dead endpoint must
# degrade silently (register still succeeds, nothing pushed).
MW_BODY = json.dumps({"seats": [{"seat": "claude/default/primary", "state": "available",
                                 "window": "PT5H/5h", "quota": "55.0/100.0 percent (45% used)",
                                 "reset_at": None, "avail": None,
                                 "freshness": "fresh", "observations": 3}]}).encode()


class _MwHandler(http.server.BaseHTTPRequestHandler):
    last_auth = None

    def do_GET(self):
        _MwHandler.last_auth = self.headers.get("Authorization")
        if self.path == "/v1/quotas":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(MW_BODY)))
            self.end_headers()
            self.wfile.write(MW_BODY)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


def register_via_cli(agent_id, extra_env):
    env = dict(os.environ, METEWRIGHT_URL=extra_env.get("METEWRIGHT_URL", ""))
    env.pop("PARTYLINE_NO_QUOTA", None)
    env.update(extra_env)
    if TOKEN:
        env["PARTYLINE_TOKEN"] = TOKEN
    return subprocess.run(
        [sys.executable, "-m", "covasant_partyline.cli", "--url", URL,
         "register", agent_id, "--owner", "validate", "--repo", "quota-validate"],
        env=env, capture_output=True, text=True, timeout=60)


if importlib.util.find_spec("covasant_partyline") is None:
    print("SKIP: covasant_partyline not importable in this interpreter — run with the repo .venv "
          "(auto-report legs untested)")
else:
    srv = http.server.HTTPServer(("127.0.0.1", 0), _MwHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    mw_url = f"http://127.0.0.1:{srv.server_port}"

    C, D, E = "zz_quota_auto_a", "zz_quota_auto_b", "zz_quota_auto_c"
    r = register_via_cli(C, {"METEWRIGHT_URL": mw_url})
    row = agent_row(C)
    check("POS: register auto-reports quota via the local API",
          r.returncode == 0 and row and row.get("quota_summary") == "claude/primary 55% available",
          f"rc={r.returncode} {row and row.get('quota_summary')} {r.stderr[-200:]}")

    r = register_via_cli(D, {"METEWRIGHT_URL": "http://127.0.0.1:1"})
    row = agent_row(D)
    check("NEG: dead metewright API -> register succeeds, nothing pushed",
          r.returncode == 0 and row and row.get("quota") is None,
          f"rc={r.returncode} {row and row.get('quota_summary')} {r.stderr[-200:]}")

    r = register_via_cli(E, {"METEWRIGHT_URL": mw_url, "PARTYLINE_NO_QUOTA": "1"})
    row = agent_row(E)
    check("NEG: PARTYLINE_NO_QUOTA=1 opts the host out",
          r.returncode == 0 and row and row.get("quota") is None,
          f"rc={r.returncode} {row and row.get('quota_summary')}")

    # POS: user.json metewrightUrl + metewrightToken resolve without env vars —
    # the remote-metewright deployment path (e.g. http://100.x.x.x:8780 + bearer).
    import pathlib
    import tempfile

    with tempfile.TemporaryDirectory() as home:
        cfgdir = pathlib.Path(home) / ".partyline"
        cfgdir.mkdir()
        (cfgdir / "user.json").write_text(json.dumps(
            {"metewrightUrl": mw_url, "metewrightToken": "val-token"}))
        r = register_via_cli("zz_quota_auto_cfg",
                             {"METEWRIGHT_URL": "", "METEWRIGHT_TOKEN": "", "HOME": home})
    row = agent_row("zz_quota_auto_cfg")
    check("POS: user.json metewrightUrl+token drive the auto-report",
          r.returncode == 0 and row and row.get("quota_summary") == "claude/primary 55% available"
          and _MwHandler.last_auth == "Bearer val-token",
          f"rc={r.returncode} auth={_MwHandler.last_auth} "
          f"{row and row.get('quota_summary')} {r.stderr[-200:]}")
    srv.shutdown()

call("PATCH", f"/api/agents/{A}/quota", {"quota": None})  # leave the seat clean
print("RESULT: " + ("PASS" if failed == 0 else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
