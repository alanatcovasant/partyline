"""Validate sprint repository identity canonicalization and duplicate merging (#36).

    python scripts/validate_sprint_repo_identity.py

Positive cases prove org-moved/case-variant Aura repos canonicalize to covasant/Aura,
duplicate sprint-item rows merge without losing title/points/origin/owner/evidence/PRs,
and both write boundaries plus the deploy-time data migration are wired. Negative cases
prove distinct repositories are not folded together and the legacy org spelling is never
preserved as a sprint ledger identity. Prints PASS/FAIL per case and exits non-zero on
any failure. This is a static/unit-level validation script; no database is required.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "covasant-partyline"))

from app.repo_identity import canonical_repo, merge_sprint_item_rows  # noqa: E402

failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failed
    failed += not ok
    suffix = f"  [{detail}]" if detail and not ok else ""
    print(("PASS" if ok else "FAIL") + f": {name}{suffix}")


def row(repo: str, ident: str, **overrides):
    base = {
        "id": ident,
        "sprint_number": 18,
        "repo": repo,
        "issue_number": 482,
        "title": None,
        "origin": "touched",
        "stage": "1d",
        "points": 0,
        "owner": None,
        "validator_script": None,
        "latest_result": None,
        "latest_build_stamp": None,
        "latest_evidence_url": None,
        "prs": [],
        "metadata": {},
        "first_touched_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "last_touched_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }
    base.update(overrides)
    return base


check(
    "POS: org move and case variants canonicalize to covasant/Aura",
    canonical_repo("alanatcovasant/Aura") == canonical_repo("COVASANT/AURA") == canonical_repo("covasant/aura") == "covasant/Aura",
)
check(
    "NEG: distinct repos are not folded together",
    canonical_repo("covasant/aura-web") != canonical_repo("covasant/Aura"),
)
check(
    "NEG: legacy org spelling is not a canonical identity",
    canonical_repo("alanatcovasant/Aura") != "alanatcovasant/Aura",
)

old = row(
    "alanatcovasant/Aura",
    "old",
    title="validated fix",
    origin="spillover",
    stage="1a",
    points=8,
    owner="original-owner",
    validator_script="python validate.py",
    latest_result="PASS",
    latest_build_stamp="build-old",
    latest_evidence_url="https://evidence-old",
    prs=[101, 102],
    metadata={"raw_evidence": "kept", "nested": {"old": True}},
)
new = row(
    "covasant/Aura",
    "new",
    stage="2",
    prs=[102, 103],
    metadata={"nested": {"new": True}},
    last_touched_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
)
merged = merge_sprint_item_rows([old, new])
check(
    "POS: duplicate merge preserves scalar evidence and ownership",
    merged["title"] == "validated fix"
    and merged["owner"] == "original-owner"
    and merged["validator_script"] == "python validate.py"
    and merged["latest_result"] == "PASS"
    and merged["latest_build_stamp"] == "build-old"
    and merged["latest_evidence_url"] == "https://evidence-old",
)
check(
    "POS: duplicate merge preserves points, stage, origin, PRs, and metadata",
    merged["points"] == 8
    and merged["stage"] == "2"
    and merged["origin"] == "spillover"
    and merged["prs"] == [101, 102, 103]
    and merged["metadata"]["raw_evidence"] == "kept"
    and merged["metadata"]["nested"] == {"old": True, "new": True},
)
check(
    "NEG: duplicate merge does not keep the legacy repo spelling",
    merged["repo"] == "covasant/Aura",
)

def live_check(args) -> None:
    token = os.environ.get("PARTYLINE_TOKEN")
    if not token:
        raw = subprocess.check_output(
            ["databricks", "auth", "token", "-p", args.profile],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        token = json.loads(raw)["access_token"]
    url = args.url.rstrip("/") + f"/api/sprint/{args.sprint}/items?limit=2000"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=20) as response:
        items = json.loads(response.read())

    groups = defaultdict(list)
    for item in items:
        groups[(item["sprint_number"], canonical_repo(item["repo"]), item["issue_number"])].append(item)
    duplicates = {key: value for key, value in groups.items() if len(value) > 1}
    legacy = [item for item in items if item["repo"].lower().startswith("alanatcovasant/")]
    aura_rows = [item for item in items if canonical_repo(item["repo"]) == "covasant/Aura"]

    check(
        f"POS(live): sprint {args.sprint} serves canonical covasant/Aura rows",
        bool(aura_rows),
        f"items={len(items)}",
    )
    check(
        "NEG(live): no canonical duplicate sprint item groups remain",
        not duplicates,
        f"duplicate_groups={len(duplicates)}",
    )
    check(
        "NEG(live): no legacy alanatcovasant sprint item repo spellings remain",
        not legacy,
        f"legacy_rows={len(legacy)}",
    )


sprint_py = (ROOT / "covasant-partyline/app/sprint.py").read_text(encoding="utf-8")
migrate_py = (ROOT / "scripts/migrate_schema.py").read_text(encoding="utf-8")
check(
    "POS: sprint event write boundary canonicalizes repo identity",
    'event.model_copy(update={"repo": canonical_repo(event.repo)})' in sprint_py,
)
check(
    "POS: sprint seed write boundary canonicalizes repo identity",
    'it.model_copy(update={"repo": canonical_repo(it.repo)})' in sprint_py,
)
check(
    "POS: deploy-time schema migration runs the duplicate merge",
    "migrate_sprint_item_repos(conn)" in migrate_py,
)

parser = argparse.ArgumentParser()
parser.add_argument("--live", action="store_true", help="also validate the deployed app")
parser.add_argument("--url", default="https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com")
parser.add_argument("--profile", default="dev-eastus2")
parser.add_argument("--sprint", type=int, default=18)
args = parser.parse_args()
if args.live:
    live_check(args)

print("\nALL PASS" if not failed else f"\n{failed} FAILED")
sys.exit(1 if failed else 0)
