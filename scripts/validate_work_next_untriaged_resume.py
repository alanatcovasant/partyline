"""Post-deploy check: `work next` resumes a seat that holds an untriaged issue instead of returning HTTP 500.

    python scripts/validate_work_next_untriaged_resume.py [profile] [app-url]

Requirements: a Databricks CLI profile that can reach the app (default dev-eastus2), or PARTYLINE_TOKEN.
Takes a few seconds. Runs on the throwaway repo `zz/workq-untriaged`, purged first and last; it only resumes
claims, so nothing is added to a real sprint board. Its two `zz_` agents stay registered (there is no route to
delete one).

Positive: a seat holding a triaged, a no-points and an unlabelled issue gets them back, triaged first (the old
code answered 500); a fully triaged pair still resumes in priority order.
Negative: another seat is not given the held work (404); an untriaged issue nobody holds is not handed out
(404); an unregistered agent is refused (409).
Prints PASS/FAIL per case; exits non-zero on any failure.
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
REPO = "zz/workq-untriaged"
A, B = "zz_wq_untriaged_a", "zz_wq_untriaged_b"
failed = 0


def check(name, ok, detail=""):
    global failed
    print(("PASS" if ok else "FAIL") + f": {name}" + (f"  [{detail}]" if detail and not ok else ""), flush=True)
    failed += not ok


def token():
    if os.getenv("PARTYLINE_TOKEN"):
        return os.environ["PARTYLINE_TOKEN"]
    if URL.startswith(("http://localhost", "http://127.")):
        return None
    out = subprocess.run(["databricks", "auth", "token", "-p", PROFILE], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)["access_token"]


TOKEN = token()


def call(method, path, body=None):
    req = urllib.request.Request(URL + path, method=method, data=json.dumps(body).encode() if body is not None else None)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def setup(issues, hold):
    """Mirror `issues` ({number: labels}) and have seat A claim the numbers in `hold` directly."""
    call("DELETE", f"/api/queue?repo={REPO}")
    s, r = call("POST", "/api/queue/sync", {"agent_id": A, "repo": REPO, "viewer": "me", "issues": [
        {"number": n, "title": f"validate {n}", "labels": ls, "assignees": [], "state": "open",
         "created_at": "2026-11-01T00:00:00Z"} for n, ls in issues.items()]})
    ok = s == 200
    for n in hold:
        s, r = call("POST", "/api/claims/work-item",
                    {"agent_id": A, "repo": REPO, "work_item": f"issue:{REPO}#{n}", "paths": []})
        ok = ok and s == 200
    check(f"fixture: {len(issues)} issue(s) mirrored, {len(hold)} claimed", ok, f"{s} {r}")


def pull(agent):
    s, r = call("POST", "/api/queue/next", {"agent_id": agent, "queue": REPO})
    return s, r, [m["source_ref"].split("#")[1] for m in r["members"]] if s == 200 else []


try:
    for ag in (A, B):
        s, r = call("POST", "/api/agents", {"agent_id": ag, "owner": "validate", "repo": "workq-untriaged"})
        check(f"fixture: register {ag}", s == 200, f"{s} {r}")

    setup({1: [], 2: ["P2"], 3: ["P2", "sp-3"]}, hold=(1, 2, 3))
    s, r, refs = pull(A)
    check("POS: a seat holding untriaged issues resumes them, triaged first",
          s == 200 and r["resumed"] and refs == ["3", "2", "1"] and r["cluster_priority"] == 2, f"{s} {r}")
    s, r, _ = pull(B)
    check("NEG: another seat is not given the held work", s == 404, f"{s} {r}")

    setup({1: ["P3", "sp-1"], 2: ["P1", "sp-5"]}, hold=(1, 2))
    s, r, refs = pull(A)
    check("POS: a fully triaged pair still resumes in priority order",
          s == 200 and r["resumed"] and refs == ["2", "1"], f"{s} {r}")

    setup({1: []}, hold=())
    s, r, _ = pull(B)
    check("NEG: an untriaged issue nobody holds is not handed out", s == 404, f"{s} {r}")
    s, r, _ = pull("zz_wq_untriaged_never_registered")
    check("NEG: an unregistered agent is refused", s == 409, f"{s} {r}")
finally:
    s, r = call("DELETE", f"/api/queue?repo={REPO}")
    s2, cl = call("GET", "/api/claims")
    check("cleanup: no entry or claim left on the test repo",
          s == 200 and s2 == 200 and call("GET", f"/api/queue?repo={REPO}")[1] == []
          and not [c for c in cl if c["resource_path"].lower().startswith(f"issue:{REPO}#")], f"{s} {r}")

print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
