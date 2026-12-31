"""Post-deploy check: unified Admin screen API surface (#146).

    python scripts/validate_admin_screen.py [profile] [app-url]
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
LOCAL = URL.startswith(("http://localhost", "http://127."))
failed = 0


def check(name, ok, detail=""):
    global failed
    print(("PASS" if ok else "FAIL") + f": {name}" + (f"  [{detail}]" if detail and not ok else ""), flush=True)
    failed += not ok


def token():
    if LOCAL or os.getenv("PARTYLINE_TOKEN"):
        return os.getenv("PARTYLINE_TOKEN")
    out = subprocess.run(["databricks", "auth", "token", "-p", PROFILE], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)["access_token"]


TOKEN = token()


def call(method, path, body=None):
    req = urllib.request.Request(
        URL + path, method=method, data=json.dumps(body).encode() if body is not None else None
    )
    req.add_header("Content-Type", "application/json")
    if TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


s, body = call("GET", "/")
check("dashboard HTML is served", s == 200 and "<div id=\"root\">" in body, f"{s}")
s, _ = call("GET", "/api/roles")
check("roles endpoint responds", s == 200, str(s))
s, _ = call("GET", "/api/roles/log?limit=10")
check("change log endpoint responds", s == 200, str(s))
s, _ = call("GET", "/api/admin/seats")
check("admin seats endpoint responds", s == 200, str(s))
s, _ = call("POST", "/api/admin/seats/nonexistent/retire", {"agent_id": "zz_not_admin", "reason": "test"})
check("non-admin seat mutation refused (403)", s == 403, str(s))

print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
