#!/usr/bin/env python3
"""Deployed-app validator for #51 (three-tier GitHub sync) + #78 (poison refs).

Covers: TTL stale marking + tier-ordered queue (tier 1/2), fire-and-forget
github.* emit bus (3a), HMAC webhook (3b), and dead-state for unresolvable refs.
Uses sprint 998 scratch items; the webhook secret is read from env
GITHUB_WEBHOOK_SECRET or ~/.config/partyline/github-webhook-secret.
"""
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

BASE = os.getenv(
    "PARTYLINE_URL",
    "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com",
).rstrip("/")
TOKEN = os.getenv("PARTYLINE_TOKEN")
if not TOKEN:
    out = subprocess.check_output(
        ["databricks", "auth", "token", "-p", "dev-eastus2"], text=True)
    TOKEN = json.loads(out)["access_token"]

WH_SECRET = os.getenv("GITHUB_WEBHOOK_SECRET")
if not WH_SECRET:
    p = Path.home() / ".config" / "partyline" / "github-webhook-secret"
    WH_SECRET = p.read_text().strip() if p.exists() else None

FAILURES = []


def req(method, path, body=None, headers=None, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    r = urllib.request.Request(BASE + path, data=data, method=method)
    r.add_header("Authorization", f"Bearer {TOKEN}")
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    if data:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or "null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or "null")
        except Exception:
            return e.code, None


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{' — ' + detail if detail and not cond else ''}")
    if not cond:
        FAILURES.append(name)


# ------------------------------------------------------------------
# Tier 1/2: TTL stale marking happens inside list_refresh_queue, and the
# queue is ordered active-first. Open sprint-998 items were never refreshed
# (github_refresh_at NULL) so they should appear as pending 'ttl-stale'.
st, q = req("GET", "/api/sprint/refresh-queue?pending=true&limit=5000")
pend998 = [p for p in (q or []) if p.get("sprint_number") == 998]
check("TTL scan enqueues never-refreshed open items (tier 1)",
      any(p.get("reason") == "ttl-stale" for p in pend998),
      f"{len(pend998)} pending on 998")

st, items = req("GET", "/api/sprint/998/items?limit=500")
stale_items = [i for i in (items or []) if i.get("github_stale")]
check("github_stale flag set on stale items", bool(stale_items))

# ------------------------------------------------------------------
# #78 poison refs: report a fetch failure on an unresolvable (bare) repo ref
# → dead at once; re-enqueue signals must NOT resurrect it.
# Use a real pending ref on 998 if present, else seed one.
ref = pend998[0] if pend998 else None
if ref:
    for _ in range(3):
        st, r = req("POST", "/api/sprint/998/github-sync",
                    {"items": [], "failed": [{"repo": ref["repo"],
                                              "issue_number": ref["issue_number"],
                                              "error": "validator forced failure"}]})
    # 3rd failure crosses the attempts>=3 threshold → dead (bare repo → dead at 1st)
    st, qall = req("GET", "/api/sprint/refresh-queue?pending=false&limit=5000")
    dead = [p for p in (qall or []) if p.get("sprint_number") == 998
            and p.get("repo") == ref["repo"] and p.get("issue_number") == ref["issue_number"]
            and p.get("state") == "dead"]
    check("failed ref marked dead after attempts>=3", bool(dead),
          f"state={dead[0]['state'] if dead else 'not found'}")
    # signal must not resurrect dead rows
    req("POST", "/api/events", {"event_type": "github.issue.changed", "source": "validator",
                                "repo": ref["repo"], "attributes": {"issue_number": ref["issue_number"]}})
    st, qall = req("GET", "/api/sprint/refresh-queue?pending=false&limit=5000")
    still = [p for p in (qall or []) if p.get("sprint_number") == 998
             and p.get("repo") == ref["repo"] and p.get("issue_number") == ref["issue_number"]
             and p.get("state") == "dead"]
    check("dead ref not resurrected by new signal", bool(still))
else:
    check("failed ref marked dead after attempts>=3", False, "no pending ref on 998")
    check("dead ref not resurrected by new signal", False, "no pending ref on 998")

# ------------------------------------------------------------------
# 3a: fire-and-forget emit bus — github.* event enqueues refresh for an
# item on a live sprint board (partyline#51 is on sprint 19).
st, r = req("POST", "/api/events", {
    "event_type": "github.issue.changed", "source": "validator",
    "repo": "alanatcovasant/partyline",
    "attributes": {"issue_number": 51}})
check("github.* emit enqueues refresh for enrolled issue",
      st == 200 and (r.get("refresh_enqueued") or 0) >= 1, f"{st} {r}")

# non-github event does NOT enqueue
st, r = req("POST", "/api/events", {
    "event_type": "work.pinged", "source": "validator",
    "repo": "alanatcovasant/partyline",
    "attributes": {"issue_number": 51}})
check("non-github emit does not enqueue", st == 200 and "refresh_enqueued" not in r, f"{r}")

# ------------------------------------------------------------------
# 3b: webhook — unsigned/bad-signature must 401 when secret configured.
payload = json.dumps({"repository": {"full_name": "alanatcovasant/partyline"},
                      "issue": {"number": 51}, "action": "labeled"}).encode()
st, _ = req("POST", "/api/webhooks/github", raw=payload,
            headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": "sha256=bad"})
check("webhook bad signature rejected 401", st == 401, f"got {st}")

if WH_SECRET:
    sig = "sha256=" + hmac.new(WH_SECRET.encode(), payload, hashlib.sha256).hexdigest()
    st, r = req("POST", "/api/webhooks/github", raw=payload,
                headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": sig})
    check("webhook valid signature accepted + enqueues",
          st == 200 and r.get("enqueued", 0) >= 1, f"{st} {r}")
else:
    print("SKIP  webhook signed-positive (no GITHUB_WEBHOOK_SECRET / local secret file)")

print(f"\n{'ALL PASS' if not FAILURES else 'FAILURES: ' + ', '.join(FAILURES)}")
sys.exit(1 if FAILURES else 0)
