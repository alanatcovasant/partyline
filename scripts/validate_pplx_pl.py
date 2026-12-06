#!/usr/bin/env python3
"""Post-deploy / local validation for Perplexity CLI support (`pplx-pl`).

  python scripts/validate_pplx_pl.py [profile] [app-url] [wheel-path]

Positive: deployed wheel exposes the pplx-pl console script and pplx harness wiring;
local hook installer is a safe no-op. Negative: `pplx` is not attached as an Omnigent
session harness (it is a batch search tool, so it falls through to WATCH_ONLY), and
install_pplx_hooks() creates no files. Prints PASS/FAIL; exits non-zero on any failure.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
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
    req = urllib.request.Request(f"{URL}/{path.lstrip('/')}")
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

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        wp = td / wheel_name
        wp.write_bytes(wheel_bytes)
        with zipfile.ZipFile(wp) as z:
            names = set(z.namelist())
            ep = z.read([n for n in names if n.endswith("entry_points.txt")][0]).decode()
            hr = z.read([n for n in names if n.endswith("harness_runner.py")][0]).decode()
        check("positive: wheel exposes pplx-pl console script", "pplx-pl = covasant_partyline.harness_runner:launch_pplx" in ep)
        check("positive: harness runner wires the pplx executable", '"pplx": (("pplx",), install_pplx_hooks)' in hr)
        check("negative: unknown harness string is not wired as pplx", '"notpplx"' not in hr)

    # Local behavior checks (no side effects): installer is a safe no-op, and
    # pplx is NOT an Omnigent session harness — resolve_attach must fall through
    # to WATCH_ONLY (no launcher/path), because `pplx` runs are one-shot calls.
    sys.path.insert(0, str(ROOT / "partyline-client"))
    from covasant_partyline.harness_runner import install_pplx_hooks  # type: ignore
    from covasant_partyline.omni_runner import WATCH_ONLY, resolve_attach  # type: ignore

    before = set(Path(tempfile.gettempdir()).iterdir())
    res = install_pplx_hooks()
    after = set(Path(tempfile.gettempdir()).iterdir())
    check("positive: install_pplx_hooks() is a safe no-op (returns False)", res is False, repr(res))
    check("negative: install_pplx_hooks() creates no files", before == after)

    key, attach = resolve_attach("pplx")
    check("negative: omni-pl does not attach pplx as a session harness (WATCH_ONLY)",
          attach is WATCH_ONLY, f"key={key} attach={attach}")

    print(f"\n{'PASS' if failed == 0 else 'FAIL'}  {('all checks passed' if failed == 0 else f'{failed} check(s) failed')}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
