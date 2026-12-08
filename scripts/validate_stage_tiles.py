#!/usr/bin/env python3
"""Post-deploy validation for SprintLedger pipeline-stage tiles (#29).

Fetches the app's served JS bundle and asserts:
  positive — corrected backend-aligned stage labels are present
  positive — explicit STAGE_ORDER array is used (integer-key ordering fix)
  positive — Points % / Issues % distribution toggle is rendered
  negative — the old inverted labels are gone

    python scripts/validate_stage_tiles.py [profile] [url]
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request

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


def fetch(path: str, token: str | None) -> str:
    r = urllib.request.Request(f"{URL}/{path.lstrip('/')}")
    if token:
        r.add_header("Authorization", f"Bearer {token}")
    return urllib.request.urlopen(r, timeout=30).read().decode("utf-8", errors="replace")


def main() -> int:
    token = get_token(PROFILE)
    html = fetch("/", token)
    js_paths = re.findall(r'(?:src|href)="(/assets/index-[^"]+\.js)"', html)
    check("index.html references a JS bundle", bool(js_paths), js_paths[:1])
    bundle = fetch(js_paths[0], token) if js_paths else ""

    check("positive: corrected 1a label served",
          "Deployed, awaiting validation" in bundle)
    check("positive: corrected 1e label served",
          "Theme implementation / design" in bundle)
    check("positive: explicit STAGE_ORDER present (integer-key fix)",
          '"1a","1b","1c","1d","1e","2","2b"' in bundle.replace("'", '"'))
    check("positive: Points%/Issues% toggle rendered",
          "Points %" in bundle and "Issues %" in bundle)
    check("negative: old inverted labels absent",
          "Filed / Assigned" not in bundle and "Deployed (Pending Validation)" not in bundle)

    print()
    print("FAILED" if failed else "ALL PASSED", f"({failed} failures)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
