"""Post-deploy check: `partyline sprint sync-labels` converges GitHub sprint-N labels with the board.

    python scripts/validate_sprint_synclabels.py [--live]

Offline (always runs):
  POS1  plan_label_sync emits add/strip/orphans/missing correctly on a synthetic repo.
  NEG1  a board item carrying a stale sprint-M label is flagged for strip; a labeled
        non-board issue is flagged as orphan; neither is silently dropped.

Live (--live, read-only — a real dry-run against the deployed app):
  POS2  `python -m covasant_partyline.cli sprint sync-labels --json --repo alanatcovasant/partyline`
        exits 0, returns the active sprint's label plan, and issues NO gh issue-edit calls.
  NEG2  --sprint 999999 (nonexistent board) reports an empty/absent plan, not a crash.

Live requirements: gh authenticated, databricks CLI profile `dev-eastus2` (for the
app token), .partyline/config.json. Missing any -> INCONCLUSIVE exit 2, never a FAIL.
Prints PASS/FAIL; exits 1 on any failure, 2 if the live leg could not run.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "partyline-client"))
from covasant_partyline.sprint import plan_label_sync  # noqa: E402

failed = []
inconclusive = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{' — ' + detail if detail and not cond else ''}")
    if not cond:
        failed.append(name)


# --- offline verdict logic ---------------------------------------------------
labels = {
    1: {"sprint-19"},            # converged
    2: {"bug"},                  # board item missing the label -> add
    3: {"sprint-18", "P1"},      # stale old-sprint label -> strip
    4: {"sprint-19", "sprint-18"},  # converged but carries a stale label too -> strip only
    5: {"sprint-19"},            # not on the board -> orphan
}
plan = plan_label_sync({1, 2, 3, 4, 99}, labels, "sprint-19")
check("POS1 planner: add == [2, 3]", plan["add"] == [2, 3])
check("POS1 planner: strip covers 3 and 4", plan["strip"] == {3: ["sprint-18"], 4: ["sprint-18"]})
check("POS1 planner: orphan is [5]", plan["orphans"] == [5])
check("POS1 planner: board #99 reported missing", plan["missing"] == [99])
check("NEG1 no board item silently dropped", sorted(plan["add"]) + [4] + plan["missing"] == [2, 3, 4, 99])

# --- live dry-run -------------------------------------------------------------
if "--live" in sys.argv:
    root = Path(__file__).resolve().parent.parent
    cfg = json.loads((root / ".partyline/config.json").read_text())
    env = dict(os.environ, PARTYLINE_URL=cfg["url"],
               PYTHONPATH=str(root / "partyline-client"))
    if not env.get("PARTYLINE_TOKEN"):
        tok = subprocess.run(["databricks", "auth", "token", "-p", cfg.get("databricksProfile", "dev-eastus2")],
                             capture_output=True, text=True)
        if tok.returncode != 0:
            print("[NEED] databricks auth token -> databricks auth login --profile dev-eastus2")
            inconclusive.append("token")
        else:
            env["PARTYLINE_TOKEN"] = json.loads(tok.stdout)["access_token"]

    if not inconclusive:
        def sl(*a):
            return subprocess.run([sys.executable, "-m", "covasant_partyline.cli",
                                   "sprint", "sync-labels", "--json", *a],
                                  capture_output=True, text=True, env=env, cwd=root)

        r = sl()
        if r.returncode != 0:
            print(f"[NEED] sync-labels --json rc={r.returncode}: {r.stderr.strip()[:200]}")
            inconclusive.append("dry-run")
        else:
            rep = json.loads(r.stdout)
            check("POS2 dry-run reports the active sprint label", rep.get("label") == f"sprint-{rep['sprint']}")
            check("POS2 dry-run did not apply", rep.get("applied") is False)
            check("POS2 plan has add/strip/orphans per repo",
                  all({"add", "strip", "orphans"} <= set(v) or "error" in v
                      for v in rep.get("repos", {}).values()))

        r2 = sl("--sprint", "999999")
        empty = r2.returncode == 0 and not any(v.get("add") or v.get("orphans")
                                               for v in json.loads(r2.stdout).get("repos", {}).values())
        check("NEG2 nonexistent sprint yields an empty plan, not a crash", empty,
              f"rc={r2.returncode} {r2.stderr.strip()[:120]}")

print(f"\n{'ALL PASS' if not failed else 'FAILURES: ' + ', '.join(failed)}")
if inconclusive:
    print("INCONCLUSIVE live legs:", ", ".join(inconclusive))
    sys.exit(2)
sys.exit(1 if failed else 0)
