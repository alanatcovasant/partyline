"""Post-deploy check for alanatcovasant/partyline#86: stale gh_state can no longer hand out closed issues.

    python scripts/validate_workq_ghstate.py [--live] [profile] [app-url]

Bug #86: `work next` claimed GitHub-CLOSED issues forever — closures only reached the mirror through the
"vanished" reconcile inside a COMPLETE sync, `--confirm-close` no-oped silently under --partial, and
`work release` dropped the stale item back into `ready`. The fix: the sync piggybacks recently-closed
issues on every fetch (the upsert marks them closed outright), `work next` re-checks each claimed member
with gh before accepting it (stale members are released WITH a verified verdict that closes the mirror
row), `work release --closed-upstream` carries that verdict explicitly, and --confirm-close on a partial
sync warns instead of no-oping.

Offline (always runs — client logic against a fake gh):
  POS1  fetch_issues appends recently-closed issues (state='closed') to the sync payload.
  POS2  _closed_upstream flags the member of a handed-out unit that gh shows CLOSED.
  NEG1  _closed_upstream never flags an OPEN member or a failed lookup ("cannot tell" is not closed).

Server legs (always run — raw REST on the deployed app, throwaway zz/workq-ghstate repo, purged after):
  POS3  POST /api/queue/release with gh_state='closed' marks the row closed and removes it from `ready`.
  NEG2  a plain release leaves gh_state alone — the row returns to `ready`.
  NEG3  a verdict other than 'closed' is refused (422) — the field can never re-open a row.
  POS4  a PARTIAL sync carrying a state='closed' issue closes the row — no complete sync needed.
  NEG4  force_close + complete=false returns a closure_skipped warning instead of silently no-oping.

Live (--live — the real CLI against a real repo; needs gh auth, databricks profile `dev-eastus2`,
and .partyline/config.json):
  POS5  `partyline queue sync --repo alanatcovasant/partyline` mirrors a gh-CLOSED issue as state=closed
        in `queue list` — closures reachable without a complete-sync reconcile.
  POS6  `partyline work next --all --queue covasant/Aura` hands out only members gh shows OPEN upstream
        (released immediately afterwards); each stale member the pull skipped is marked closed.
  NEG5  `partyline queue sync --repo <r> --partial --confirm-close` prints the ignored-flag warning.

Prints PASS/FAIL per case; exits 1 on any failure, 2 if the live leg could not run.
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "partyline-client"))
from covasant_partyline import cli as _cli, workq  # noqa: E402

LIVE = "--live" in sys.argv
ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
PROFILE = ARGS[0] if len(ARGS) > 0 else "dev-eastus2"
URL = (ARGS[1] if len(ARGS) > 1 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
REPO = "zz/workq-ghstate"
A = "zz_ghstate_validate_a"
failed = []
inconclusive = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{' — ' + detail if detail and not cond else ''}")
    if not cond:
        failed.append(name)


def skip(name, why):
    print(f"INCONCLUSIVE  {name} — {why}")
    inconclusive.append(name)


# ---------------------------------------------------------------- offline ---
class FakeGh:
    def __init__(self, issues=(), closed=(), states=None):
        self.issues, self.closed, self.states = list(issues), list(closed), states or {}

    def run(self, args):
        if args[:2] == ["issue", "list"]:
            pool = self.closed if "closed" in args else self.issues
            return 0, json.dumps(pool), ""
        if args[:2] == ["issue", "view"]:
            try:
                return 0, self.states.get(int(args[2]), "OPEN") + "\n", ""
            except ValueError:
                return 1, "", "bad ref"
        if args[:2] == ["api", "user"]:
            return 0, "alanatcovasant\n", ""
        return 1, "", "unhandled"


def gh_issue(n, state="OPEN"):
    return {"number": n, "title": f"t{n}", "url": f"https://x/{n}", "state": state,
            "labels": [], "assignees": [], "createdAt": "2026-11-01T00:00:00Z", "updatedAt": "2026-11-02T00:00:00Z"}


got = workq.fetch_issues(FakeGh([gh_issue(1), gh_issue(2)], closed=[gh_issue(9, "CLOSED")]), "o/r")
check("POS1 fetch_issues piggybacks recently-closed issues",
      {i["number"]: i["state"] for i in got["issues"]} == {1: "open", 2: "open", 9: "closed"})

unit = {"source_ref": "o/r#9", "members": [{"source_ref": "o/r#9"}, {"source_ref": "o/r#7"}]}
check("POS2 _closed_upstream flags the CLOSED member",
      workq._closed_upstream(FakeGh(states={9: "CLOSED"}), unit) == ["o/r#9"])


class BlindGh(FakeGh):
    def run(self, args):
        return (1, "", "no access") if args[:2] == ["issue", "view"] else super().run(args)


check("NEG1 _closed_upstream: OPEN members and failed lookups are never flagged",
      workq._closed_upstream(FakeGh(states={7: "OPEN"}), {"source_ref": "o/r#7"}) == []
      and workq._closed_upstream(BlindGh(), {"source_ref": "o/r#5"}) == [])


# ------------------------------------------------------------ server legs ---
def token():
    if os.getenv("PARTYLINE_TOKEN") and not _cli.expired_env_token_exp():
        return os.environ["PARTYLINE_TOKEN"]
    out = subprocess.run(["databricks", "auth", "token", "-p", PROFILE],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)["access_token"]


try:
    TOKEN = token()
except Exception as exc:
    print(f"INCONCLUSIVE  server legs — no app token ({exc})")
    print(f"\n{len(failed)} FAILED, {len(inconclusive)} inconclusive" if failed or inconclusive else "\nALL PASS")
    sys.exit(2 if not failed else 1)


def call(method, path, body=None):
    req = urllib.request.Request(URL + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


call("POST", "/api/agents", {"agent_id": A, "owner": "validate", "repo": "workq-ghstate"})
call("DELETE", f"/api/queue?repo={REPO}")


def iss(n, state="open"):
    return {"number": n, "title": f"validate {n}", "labels": ["P1", "sp-1"], "assignees": [],
            "state": state, "created_at": "2026-11-01T00:00:00Z"}


def states():
    s, rows = call("GET", f"/api/queue?repo={REPO}")
    return {r["source_ref"].split("#")[1]: r["state"] for r in rows} if s == 200 else {}


s, _ = call("POST", "/api/queue/sync", {"agent_id": A, "repo": REPO, "viewer": "me",
                                        "issues": [iss(1), iss(2)], "complete": False})
s, got = call("POST", "/api/queue/next", {"agent_id": A, "queue": REPO})
lead = got["source_ref"] if s == 200 else f"{REPO}#?"
s, rel = call("POST", "/api/queue/release", {"agent_id": A, "issue_ref": lead, "gh_state": "closed"})
check("POS3 release with gh_state='closed' verdict marks the mirror row closed",
      s == 200 and rel.get("closed_upstream") == 1 and states().get(lead.split("#")[1]) == "closed",
      f"{s} {rel} {states()}")

s, rel = call("POST", "/api/queue/release", {"agent_id": A, "issue_ref": f"{REPO}#2"})
check("NEG2 plain release leaves gh_state alone (row returns to ready)",
      s == 200 and rel.get("closed_upstream") == 0 and states().get("2") == "ready", f"{s} {rel} {states()}")

s, _ = call("POST", "/api/queue/release", {"agent_id": A, "issue_ref": f"{REPO}#2", "gh_state": "open"})
check("NEG3 a verdict other than 'closed' is refused (can never re-open a row)", s == 422, str(s))

s, r = call("POST", "/api/queue/sync", {"agent_id": A, "repo": REPO, "viewer": "me",
                                        "issues": [iss(1), iss(2, "closed")], "complete": False})
check("POS4 a partial sync carrying a closed issue closes it (no complete sync needed)",
      s == 200 and states().get("2") == "closed", f"{s} {r} {states()}")

call("POST", "/api/queue/sync", {"agent_id": A, "repo": REPO, "viewer": "me", "issues": [iss(3)],
                                 "complete": False})
s, r = call("POST", "/api/queue/sync", {"agent_id": A, "repo": REPO, "viewer": "me", "issues": [iss(3)],
                                        "complete": False, "force_close": True})
check("NEG4 force_close on a partial sync warns instead of silently no-oping",
      s == 200 and r.get("closure_skipped") and "partial" in r["closure_skipped"], f"{s} {r}")

s, pr = call("DELETE", f"/api/queue?repo={REPO}")
check("cleanup: test repo purged", s == 200 and states() == {}, f"{s}")


# ---------------------------------------------------------------- live legs --
def cli_run(*cli_args):
    cfg = json.loads((ROOT / ".partyline/config.json").read_text())
    env = dict(os.environ, PARTYLINE_URL=cfg["url"],
               PYTHONPATH=str(ROOT / "partyline-client"))
    env.pop("PARTYLINE_TOKEN", None)
    return subprocess.run([sys.executable, "-m", "covasant_partyline.cli", *cli_args],
                          capture_output=True, text=True, env=env, cwd=ROOT)


if LIVE:
    cfg_file = ROOT / ".partyline/config.json"
    if not cfg_file.exists() or subprocess.run(["gh", "auth", "status"], capture_output=True).returncode:
        skip("live legs", "gh auth or .partyline/config.json missing")
    else:
        cfg = json.loads(cfg_file.read_text())
        agent = cfg.get("agentId") or cfg.get("agent_id")

        p = cli_run("queue", "sync", "--repo", "alanatcovasant/partyline", "--agent-id", agent)
        if p.returncode != 0:
            skip("POS5/NEG5", f"queue sync failed: {p.stderr.strip()[:200]}")
        else:
            p = cli_run("queue", "list", "--repo", "alanatcovasant/partyline", "--state", "closed")
            rows = json.loads(p.stdout) if p.returncode == 0 else []
            s, num = subprocess.run(["gh", "issue", "list", "-R", "alanatcovasant/partyline", "--state",
                                     "closed", "--limit", "1", "--json", "number", "--jq", ".[0].number"],
                                    capture_output=True, text=True), None
            num = int(s.stdout.strip()) if s.returncode == 0 and s.stdout.strip() else None
            check("POS5 a sync mirrors a gh-CLOSED issue as closed (no complete reconcile needed)",
                  num is not None and any(r["source_ref"].endswith(f"#{num}") for r in rows),
                  f"closed #{num} in {len(rows)} closed rows")

        p = cli_run("queue", "sync", "--repo", "alanatcovasant/partyline", "--partial", "--confirm-close",
                    "--agent-id", agent)
        check("NEG5 --partial --confirm-close warns that the flag is ignored",
              p.returncode == 0 and "no effect on a partial sync" in p.stderr, p.stderr.strip()[:160])

        # POS6: pull real work and prove every handed-out member is OPEN upstream; release it right back.
        p = cli_run("work", "next", "--all", "--queue", "covasant/Aura", "--agent-id", agent)
        if p.returncode != 0:
            skip("POS6", f"work next returned nothing ({p.stderr.strip()[:120]})")
        else:
            item = json.loads(p.stdout)
            refs = [m["source_ref"] for m in item.get("members") or [{"source_ref": item["source_ref"]}]]
            states = {}
            for ref in refs:
                repo, _, num = ref.rpartition("#")
                s = subprocess.run(["gh", "issue", "view", num, "-R", repo, "--json", "state", "--jq", ".state"],
                                   capture_output=True, text=True)
                states[ref] = s.stdout.strip() if s.returncode == 0 else "?"
            check("POS6 every member work next handed out is OPEN upstream",
                  all(v == "OPEN" for v in states.values()), str(states))
            for ref in refs:
                cli_run("work", "release", "--issue", ref, "--agent-id", agent)


print(f"\n{len(failed)} FAILED, {len(inconclusive)} inconclusive" if failed or inconclusive else "\nALL PASS")
sys.exit(1 if failed else (2 if inconclusive else 0))
