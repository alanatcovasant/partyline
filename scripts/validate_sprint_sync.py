#!/usr/bin/env python3
"""Post-deploy / local validation for sprint GitHub sync (issue #44).

Covers the pure projection logic (no DB) plus optional live API shape checks.

  python scripts/validate_sprint_sync.py            # local pure-logic checks
  python scripts/validate_sprint_sync.py --live     # also checks deployed API

Positive: refresh queue refs are extracted from GH mentions; serialization exposes
  the fields the Sprint tab reads; a deployed/closed GitHub snapshot advances stage
  and preserves PASS evidence.
Negative: bare # refs without a repo are ignored; an open snapshot with no merged PRs
  does not regress a deployed (1a) item.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request

import importlib.util

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


import types


def _load_server_sprint():
    # Server module lives at covasant-partyline/app/sprint.py (hyphenated dir).
    app_dir = os.path.join(ROOT, "covasant-partyline", "app")
    pkg = types.ModuleType("app")
    pkg.__path__ = [app_dir]
    sys.modules["app"] = pkg
    # Preload sibling modules the relative imports need.
    for name, fname in [("config", "config.py"), ("db", "db.py"), ("repo_identity", "repo_identity.py")]:
        full = f"app.{name}"
        if full in sys.modules:
            continue
        p = os.path.join(app_dir, fname)
        spec = importlib.util.spec_from_file_location(full, p, submodule_search_locations=[])
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full] = mod
        spec.loader.exec_module(mod)  # type: ignore
        setattr(pkg, name, mod)
    mod_path = os.path.join(app_dir, "sprint.py")
    spec = importlib.util.spec_from_file_location("app.sprint", mod_path, submodule_search_locations=[])
    mod = importlib.util.module_from_spec(spec)
    sys.modules["app.sprint"] = mod
    spec.loader.exec_module(mod)  # type: ignore
    return mod


_sprint = _load_server_sprint()
GithubIssueSnapshot = _sprint.GithubIssueSnapshot
_item_out = _sprint._item_out
_stage_from_github = _sprint._stage_from_github
extract_issue_refs = _sprint.extract_issue_refs

PASS = "PASS"
FAIL = "FAIL"


def check(name: str, ok: bool, detail: str = "") -> bool:
    status = PASS if ok else FAIL
    msg = f"[{status}] {name}"
    if detail:
        msg += f" — {detail}"
    print(msg)
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="also check deployed app API shape")
    ap.add_argument("--url", default=os.environ.get("PARTYLINE_URL", "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com"))
    args = ap.parse_args()

    results = []

    # Positive: issue ref extraction (explicit + bare with default repo)
    refs = extract_issue_refs("see covasant/Aura#3462 and also #3386", default_repo="covasant/Aura")
    results.append(check("positive: extract explicit and bare GH refs",
                         ("covasant/Aura", 3462) in refs and ("covasant/Aura", 3386) in refs, str(refs)))

    # Negative: bare ref with no repo is ignored (no accidental cross-repo enqueue)
    refs2 = extract_issue_refs("fixed #99", default_repo=None)
    results.append(check("negative: bare #ref without repo is ignored", refs2 == [], str(refs2)))

    # Positive: serialization exposes UI fields
    row = {
        "repo": "covasant/Aura", "issue_number": 3462, "stage": "1a", "owner": "rakesh-ande",
        "latest_result": "PASS", "latest_build_stamp": "build.20261203.1713",
        "latest_evidence_url": "https://github.com/covasant/Aura/issues/3462#issuecomment-1",
        "prs": [5200, 5201], "metadata": {"assignee": "rakesh-ande"},
    }
    out = _item_out(row)
    results.append(check("positive: item_out exposes assignee/validation/build/evidence/pr_number/stage_name",
                         out["assignee"] == "rakesh-ande" and out["validation_result"] == "PASS"
                         and out["build_stamp"] == "build.20261203.1713" and out["pr_number"] == 5201
                         and out["evidence_url"].endswith("#issuecomment-1") and "Deployed" in out["stage_name"],
                         json.dumps({k: out[k] for k in ["assignee", "validation_result", "build_stamp", "pr_number", "stage_name"]})))

    # Positive: deployed label advances stage
    snap = GithubIssueSnapshot(repo="covasant/Aura", issue_number=1, state="open", labels=["deployed", "P1"])
    results.append(check("positive: deployed label projects to stage 1a",
                         _stage_from_github(snap, "1d") == "1a", _stage_from_github(snap, "1d")))

    # Positive: closed + PASS evidence => stage 2
    snap2 = GithubIssueSnapshot(repo="covasant/Aura", issue_number=2, state="closed", labels=[], result="PASS")
    results.append(check("positive: closed issue with PASS result projects to stage 2",
                         _stage_from_github(snap2, "1a") == "2", _stage_from_github(snap2, "1a")))

    # Negative: open issue with no merged PRs does NOT regress a deployed item
    snap3 = GithubIssueSnapshot(repo="covasant/Aura", issue_number=3, state="open", labels=[], merged_prs=[])
    results.append(check("negative: open snapshot does not regress deployed(1a) to 1d",
                         _stage_from_github(snap3, "1a") == "1a", _stage_from_github(snap3, "1a")))

    if args.live:
        token = None
        profile = os.environ.get("DATABRICKS_CONFIG_PROFILE") or os.environ.get("PARTYLINE_PROFILE")
        if profile:
            try:
                token = json.loads(subprocess.run(["databricks", "auth", "token", "-p", profile], capture_output=True, text=True, check=True).stdout)["access_token"]
            except Exception:
                token = None
        if not token:
            token = os.environ.get("PARTYLINE_TOKEN")
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        url = args.url.rstrip("/") + "/api/sprint/current"
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode())
            results.append(check("positive(live): /api/sprint/current responds", isinstance(data, dict) and "sprint_number" in data, str(data.get("sprint_number"))))
        except Exception as e:
            results.append(check("positive(live): /api/sprint/current responds", False, str(e)))
        # Shape check: items endpoint includes serialized fields (post-deploy).
        try:
            sn = data.get("sprint_number", 18) if isinstance(data, dict) else 18
            req = urllib.request.Request(args.url.rstrip("/") + f"/api/sprint/{sn}/items?limit=1", headers=headers)
            with urllib.request.urlopen(req, timeout=20) as r:
                items = json.loads(r.read().decode())
            if items:
                it = items[0]
                has = all(k in it for k in ["assignee", "stage_name", "validation_result", "evidence_url"])
                results.append(check("positive(live): item shape includes assignee/stage_name/validation_result/evidence_url", has, ",".join(sorted(it.keys())[:8])))
            else:
                results.append(check("positive(live): item shape includes assignee/stage_name/validation_result/evidence_url", True, "no items returned; shape check skipped"))
        except Exception as e:
            results.append(check("positive(live): sprint items endpoint responds", False, str(e)))

    ok = all(results)
    print(f"\n{'ALL PASS' if ok else 'SOME FAILED'} ({sum(results)}/{len(results)})")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
