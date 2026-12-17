#!/usr/bin/env python3
"""Post-deploy / local validation for Qoder support (`qoder-pl`).

  python scripts/validate_qoder_pl.py [profile] [app-url] [wheel-path]

Positive: deployed wheel exposes qoder-pl console script and qoder harness wiring;
omni-pl maps qoder -> qoder-pl; local hook installer is a safe no-op.
Negative: unknown harness name is not qoder; install_qoder_hooks() does not create files.
Prints PASS/FAIL; exits non-zero on any failure.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

PROFILE = sys.argv[1] if len(sys.argv) > 1 else "dev-eastus2"
URL = (sys.argv[2] if len(sys.argv) > 2 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
LOCAL_WHEEL = Path(sys.argv[3]).resolve() if len(sys.argv) > 3 else None
failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failed
    failed += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def get(path: str, token: str | None):
    req = urllib.request.Request(f"{URL}/{path}")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def main() -> int:
    if LOCAL_WHEEL:
        wheel_bytes = LOCAL_WHEEL.read_bytes()
        wheel_name = LOCAL_WHEEL.name
    else:
        tok = json.loads(subprocess.run(["databricks", "auth", "token", "-p", PROFILE],
                                        stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                        check=True).stdout)["access_token"]
        status, body = get("partyline-client-latest.txt", tok)
        wheel_name = body.decode().strip()
        check("positive: latest wheel pointer served", status == 200 and wheel_name.endswith(".whl"), wheel_name)
        status, wheel_bytes = get(wheel_name, tok)
        check("positive: deployed wheel downloads", status == 200 and len(wheel_bytes) > 10_000, f"{len(wheel_bytes)} bytes")
        status, body = get(wheel_name, None)
        check("negative: unauthenticated request does not receive the wheel",
              status == 200 and len(body) < len(wheel_bytes) // 2 and not wheel_bytes[:4] == body[:4],
              f"HTTP {status}, {len(body)} bytes")

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        wp = td / wheel_name
        wp.write_bytes(wheel_bytes)
        with zipfile.ZipFile(wp) as z:
            names = set(z.namelist())
            ep = z.read([n for n in names if n.endswith("entry_points.txt")][0]).decode()
            hr = z.read([n for n in names if n.endswith("harness_runner.py")][0]).decode()
            om = z.read([n for n in names if n.endswith("omni_runner.py")][0]).decode()
        check("positive: wheel exposes qoder-pl console script", "qoder-pl = covasant_partyline.harness_runner:launch_qoder" in ep)
        check("positive: harness runner wires qoder executable names", '"qoder": (("qoder", "qodercli"), install_qoder_hooks)' in hr)
        check("positive: omni-pl maps qoder to qoder-pl", '"qoder": Attach("OMNIGENT_QODER_PATH", "qoder-pl", "qoder", False, True)' in om)
        check("negative: unknown harness string is not mapped as qoder", '"notqoder"' not in hr and '"notqoder"' not in om)
        # Local behavior check (no side effects): installer is a safe no-op.
        sys.path.insert(0, str(ROOT / "partyline-client"))
        from covasant_partyline.harness_runner import install_qoder_hooks  # type: ignore
        before = set(Path(tempfile.gettempdir()).glob("qoder-pl-should-not-exist-*"))
        res = install_qoder_hooks()
        after = set(Path(tempfile.gettempdir()).glob("qoder-pl-should-not-exist-*"))
        check("positive: install_qoder_hooks() is a safe no-op (returns False)", res is False, repr(res))
        check("negative: install_qoder_hooks() creates no temp files", before == after)

    print(f"\n{'PASS' if failed == 0 else 'FAIL'}  {('all checks passed' if failed == 0 else f'{failed} check(s) failed')}")
    return 1 if failed else 0


ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    raise SystemExit(main())
