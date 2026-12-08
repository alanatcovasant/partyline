#!/usr/bin/env python3
"""Post-deploy / local validation for sprint GitHub sync (#44).

Positive:
  - items API serializes UI fields (assignee/validation_result/build_stamp/stage_name)
  - record-event enqueues the ref; a second signal keeps one pending row (idempotent)
  - github-sync snapshot with `deployed` label lifts stage to 1a and fills
    owner/prs/points; a closed issue closes to 2b (no PASS evidence)
Negative:
  - an open snapshot with no labels/PRs does NOT regress the lifted stage
  - a ref on no sprint board is NOT enqueued (message mention of a stray ref)

Uses scratch sprint 997 and repo zz/validator — no real-repo writes.

    python scripts/validate_sprint_sync.py [profile] [url]
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

PROFILE = sys.argv[1] if len(sys.argv) > 1 else "dev-eastus2"
URL = (sys.argv[2] if len(sys.argv) > 2 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
SPRINT = 997
REPO = "zz/validator"
ISSUE = 9001
STRAY = "zz/nowhere#9999"
failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failed
    failed += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def get_token(profile: str) -> str | None:
    try:
        return json.loads(subprocess.run(["databricks", "auth", "token", "-p", profile],
                                        stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                        check=True).stdout)["access_token"]
    except Exception:
        return os.environ.get("PARTYLINE_TOKEN")


def req(method: str, path: str, token: str | None, body=None):
    url = f"{URL}/{path.lstrip('/')}"
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    if token:
        r.add_header("Authorization", f"Bearer {token}")
    if data:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {"error": str(e)}


def pending_refs(token, want: str) -> int:
    st, rows = req("GET", "/api/sprint/refresh-queue?pending=true&limit=5000", token)
    return sum(1 for r in rows if f"{r['repo']}#{r['issue_number']}" == want) if st == 200 else -1


def get_item(token) -> dict:
    st, items = req("GET", f"/api/sprint/{SPRINT}/items?limit=5000", token)
    return next((i for i in items if i["repo"] == REPO and i["issue_number"] == ISSUE), {}) if st == 200 else {}


def main() -> int:
    token = get_token(PROFILE)

    # Seed a scratch item on the scratch board.
    st, r = req("POST", f"/api/sprint/{SPRINT}/seed", token, {
        "sprint_number": SPRINT,
        "items": [{"repo": REPO, "issue_number": ISSUE, "title": "sync validation scratch",
                   "stage": "1d", "origin": "touched", "points": 0}]})
    check("scratch item seeded on sprint 997", st == 200, f"status={st}")

    it = get_item(token)
    check("items serialize UI fields",
          all(k in it for k in ("assignee", "owner_agent_id", "validation_result",
                                "build_stamp", "evidence_url", "pr_number", "stage_name")),
          f"stage_name={it.get('stage_name')!r}")

    # record-event signal enqueues the ref.
    req("POST", f"/api/sprint/{SPRINT}/events", token, {
        "issue_number": ISSUE, "repo": REPO, "event_type": "claimed",
        "agent_id": "validate_sync_1", "payload": {"note": "sync validation"}})
    n = pending_refs(token, f"{REPO}#{ISSUE}")
    check("record-event enqueues the ref", n == 1, f"pending={n}")

    # A second signal (message mention) stays one pending row — idempotent.
    st, r = req("POST", "/api/messages", token, {
        "agent_id": "validate_sync_1", "message_type": "status",
        "summary": f"sync probe on {REPO}#{ISSUE}", "payload": f"mention {REPO}#{ISSUE}"})
    n = pending_refs(token, f"{REPO}#{ISSUE}")
    check("second signal keeps one pending row (idempotent)", n == 1, f"pending={n}")

    # Negative: a ref on no board is not enqueued.
    st, r = req("POST", "/api/messages", token, {
        "agent_id": "validate_sync_1", "message_type": "status",
        "summary": f"stray ref {STRAY}", "payload": f"stray ref {STRAY}"})
    n = pending_refs(token, STRAY)
    check("stray ref not enqueued", n == 0, f"pending={n}")

    # Positive: deployed label lifts stage + fills fields.
    st, r = req("POST", f"/api/sprint/{SPRINT}/github-sync", token, {"items": [{
        "repo": REPO, "issue_number": ISSUE, "gh_state": "open",
        "assignees": ["validator-bot"], "labels": ["deployed"],
        "merged_prs": [42], "points": 5}]})
    it = get_item(token)
    check("github-sync applied + lifted to 1a",
          st == 200 and r.get("applied") == 1 and it.get("stage") == "1a",
          f"applied={r.get('applied')} stage={it.get('stage')}")
    check("snapshot filled prs/points, kept event-set owner",
          it.get("owner") == "validate_sync_1" and 42 in (it.get("prs") or []) and it.get("points") == 5,
          f"owner={it.get('owner')} prs={it.get('prs')} pts={it.get('points')}")
    n = pending_refs(token, f"{REPO}#{ISSUE}")
    check("queue row marked refreshed", n == 0, f"pending={n}")

    # Negative: bare open snapshot never regresses.
    st, r = req("POST", f"/api/sprint/{SPRINT}/github-sync", token, {"items": [{
        "repo": REPO, "issue_number": ISSUE, "gh_state": "open",
        "assignees": [], "labels": [], "merged_prs": []}]})
    it = get_item(token)
    check("open snapshot does not regress stage", it.get("stage") == "1a",
          f"stage={it.get('stage')}")

    # Positive: closed without PASS closes to 2b.
    st, r = req("POST", f"/api/sprint/{SPRINT}/github-sync", token, {"items": [{
        "repo": REPO, "issue_number": ISSUE, "gh_state": "closed",
        "assignees": [], "labels": [], "merged_prs": []}]})
    it = get_item(token)
    check("closed issue closes to 2b (no PASS evidence)", it.get("stage") == "2b",
          f"stage={it.get('stage')}")

    print()
    print("FAILED" if failed else "ALL PASSED", f"({failed} failures)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
