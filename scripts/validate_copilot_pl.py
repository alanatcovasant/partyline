#!/usr/bin/env python3
"""Post-deploy / local validation for GitHub Copilot CLI support (`copilot-pl`).

  python scripts/validate_copilot_pl.py [profile] [app-url] [wheel-path]

Positive: deployed wheel exposes the copilot-pl console script, copilot harness wiring,
and the copilot_hook dispatcher; install_copilot_hooks() writes the four managed events
(sessionStart, userPromptSubmitted, agentStop, notification) into a namespaced
partyline.json, preserves pre-existing foreign entries, and is idempotent; copilot is
attachable by Omnigent. Negative: installer rejects a malformed hooks file instead of
clobbering it. Prints PASS/FAIL; exits non-zero on any failure.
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

EVENTS = ("sessionStart", "userPromptSubmitted", "agentStop", "notification")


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
        check("positive: deployed wheel downloads", status == 200 and len(wheel_bytes) > 10_000,
              f"{len(wheel_bytes)} bytes")

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        wp = td / wheel_name
        wp.write_bytes(wheel_bytes)
        with zipfile.ZipFile(wp) as z:
            names = set(z.namelist())
            ep = z.read([n for n in names if n.endswith("entry_points.txt")][0]).decode()
            hr = z.read([n for n in names if n.endswith("harness_runner.py")][0]).decode()
            hook_mod = z.read([n for n in names if n.endswith("copilot_hook.py")][0]).decode()
        check("positive: wheel exposes copilot-pl console script",
              "copilot-pl = covasant_partyline.harness_runner:launch_copilot" in ep)
        check("positive: harness runner wires the copilot executable",
              '"copilot": (("copilot",), install_copilot_hooks)' in hr)
        check("positive: hook dispatcher covers all four events",
              all(e in hook_mod for e in EVENTS))
        check("negative: unknown harness string is not wired as copilot", '"notcopilot"' not in hr)

    # Local behavior checks: installer writes the four events into a namespaced file,
    # keeps foreign entries, is idempotent, and refuses malformed files.
    sys.path.insert(0, str(ROOT / "partyline-client"))
    from covasant_partyline.harness_runner import install_copilot_hooks  # type: ignore
    from covasant_partyline.omni_runner import resolve_attach  # type: ignore

    with tempfile.TemporaryDirectory() as td:
        hooks_file = Path(td) / "partyline.json"
        hooks_file.write_text(json.dumps({"version": 1, "hooks": {"sessionStart": [
            {"type": "command", "bash": "echo keepme", "timeoutSec": 5}]}}), encoding="utf-8")
        res = install_copilot_hooks(hooks_file)
        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        hooks = data["hooks"]
        check("positive: installer wrote all four managed events", all(e in hooks for e in EVENTS))
        check("positive: each event invokes copilot_hook with its name",
              all(any("covasant_partyline.copilot_hook " + e in str(x.get("bash", ""))
                      for x in hooks[e]) for e in EVENTS))
        check("positive: foreign entries are preserved",
              any(x.get("bash") == "echo keepme" for x in hooks["sessionStart"]))
        again = install_copilot_hooks(hooks_file)
        ours = [x for e in EVENTS for x in json.loads(hooks_file.read_text())["hooks"][e]
                if "copilot_hook" in str(x.get("bash", ""))]
        check("positive: re-install is idempotent (one entry per event)",
              len(ours) == len(EVENTS), f"{len(ours)} entries")

        bad = Path(td) / "bad.json"
        bad.write_text("not json", encoding="utf-8")
        try:
            install_copilot_hooks(bad)
            check("negative: malformed hooks file is refused", False, "no error raised")
        except Exception:
            check("negative: malformed hooks file is refused", True)

    key, attach = resolve_attach("copilot")
    check("positive: omni-pl can attach copilot as a session harness",
          attach.pl_bin == "copilot-pl" and attach.hooks == "copilot", f"key={key} attach={attach}")

    print(f"\n{'PASS' if failed == 0 else 'FAIL'}  "
          f"{('all checks passed' if failed == 0 else f'{failed} check(s) failed')}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
