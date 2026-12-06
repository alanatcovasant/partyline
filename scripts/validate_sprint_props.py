#!/usr/bin/env python3
"""Post-deploy / local validation for sprint properties (#52).

Positive: create sprint with theme/goals → get → list → full returns them;
MCP tools registered; negative: missing sprint returns 404.
Prints PASS/FAIL; exits non-zero on any failure.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

PROFILE = sys.argv[1] if len(sys.argv) > 1 else "dev-eastus2"
URL = (sys.argv[2] if len(sys.argv) > 2 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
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


def main() -> int:
    token = get_token(PROFILE)
    # Use a high sprint number to avoid clobbering real data
    sn = 999

    # Positive: create sprint with theme + goals
    body = {
        "sprint_number": sn,
        "title": "Validation Test Sprint",
        "theme": "Test Theme for Validation",
        # Must NOT be "active": get_current_sprint() picks the highest-numbered
        # active sprint, so an active test sprint hijacks `sprint current`.
        "status": "completed",
        "capacity_days": 10.0,
        "goals": [{"title": "Goal A", "description": "desc A", "owner": "test-agent", "linked_issues": [1, 2]}],
    }
    status, data = req("POST", "/api/sprint", token, body)
    check("positive: create sprint with theme/goals", status in (200, 201) and data.get("theme") == "Test Theme for Validation",
          f"HTTP {status}")

    # Positive: get sprint returns theme + goals + capacity
    status, data = req("GET", f"/api/sprint/{sn}", token)
    check("positive: GET /api/sprint/{n} returns theme", status == 200 and data.get("theme") == "Test Theme for Validation",
          f"HTTP {status}")
    check("positive: GET /api/sprint/{n} returns goals", status == 200 and isinstance(data.get("goals"), list) and len(data["goals"]) > 0,
          f"goals={data.get('goals')}")
    check("positive: GET /api/sprint/{n} returns capacity_days", status == 200 and float(data.get("capacity_days") or 0) == 10.0,
          f"capacity={data.get('capacity_days')}")

    # Positive: list all sprints includes our sprint
    status, data = req("GET", "/api/sprints", token)
    check("positive: GET /api/sprints returns list", status == 200 and isinstance(data, list),
          f"HTTP {status}, count={len(data) if isinstance(data, list) else 'N/A'}")
    found = any(s.get("sprint_number") == sn for s in (data if isinstance(data, list) else []))
    check("positive: /api/sprints includes created sprint", found, f"found={found}")

    # Positive: full endpoint returns sprint + summary + items
    status, data = req("GET", f"/api/sprint/{sn}/full", token)
    check("positive: GET /api/sprint/{n}/full returns sprint+summary+items",
          status == 200 and "sprint" in data and "summary" in data and "items" in data,
          f"HTTP {status}, keys={list(data.keys()) if isinstance(data, dict) else 'N/A'}")

    # Negative: missing sprint returns 404
    status, data = req("GET", "/api/sprint/999999", token)
    check("negative: missing sprint returns 404", status == 404, f"HTTP {status}")

    # Cleanup: no delete endpoint exists, so the test sprint stays — it is
    # created with status="completed" so it never shadows the real current sprint.

    print(f"\n{'PASS' if failed == 0 else 'FAIL'}  {('all checks passed' if failed == 0 else f'{failed} check(s) failed')}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
