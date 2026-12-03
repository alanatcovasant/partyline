"""Post-deploy release check for Muse Code support (`muse-pl`).

    python scripts/validate_muse_pl.py [profile] [app-url] [wheel-path]

With no wheel path, downloads the wheel currently served by the deployed app. A local wheel
path may be supplied for pre-merge/release-candidate validation.

Positive cases: the shipped wheel exposes `muse-pl` and its modules; the shipped installer
creates valid nested Muse hooks while preserving user settings; interactive invocations enable
SSE wake. Negative cases: malformed Muse settings are refused without being overwritten, and
non-interactive/info invocations do not start SSE wake. Prints PASS/FAIL and exits non-zero on
any failure.
"""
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
    status, body = get(wheel_name, None)
    check("negative: unauthenticated request does not receive the wheel",
          not body.startswith(b"PK"), f"HTTP {status}, {len(body)} bytes")
    if not wheel_bytes.startswith(b"PK"):
        sys.exit(1)

with tempfile.TemporaryDirectory() as td:
    wheel_path = Path(td) / wheel_name
    wheel_path.write_bytes(wheel_bytes)
    with zipfile.ZipFile(wheel_path) as z:
        names = set(z.namelist())
        eps = z.read(next(n for n in z.namelist() if n.endswith("entry_points.txt"))).decode()
        check("positive: wheel exposes muse-pl console script",
              "muse-pl = covasant_partyline.muse_runner:launch" in eps)
        check("positive: wheel ships Muse hook and SSE runner modules",
              "covasant_partyline/muse_hook.py" in names and "covasant_partyline/muse_runner.py" in names)
        extract = Path(td) / "wheel"
        z.extractall(extract)

    probe = r'''
import json
import tempfile
from pathlib import Path

from covasant_partyline import harness_runner as hr
from covasant_partyline import muse_runner as mr

result = {}

with tempfile.TemporaryDirectory() as td:
    settings = Path(td) / "settings.json"
    assert hr.install_muse_hooks(settings) is True
    assert hr.install_muse_hooks(settings) is False  # idempotent
    data = json.loads(settings.read_text())
    result["schema_version"] = data.get("schema_version")
    for event in ("SessionStart", "UserPromptSubmit", "Stop"):
        entries = data["hooks"].get(event, [])
        assert entries and isinstance(entries[0].get("hooks"), list), event
        assert entries[-1]["hooks"][0]["type"] == "command", event
        assert entries[-1]["hooks"][0]["command"].endswith("-m covasant_partyline.muse_hook"), event
    result["hooks_valid"] = True

    preserved = Path(td) / "preserved.json"
    preserved.write_text(json.dumps({
        "schema_version": 1,
        "tui": {"theme": "dark"},
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "user-hook"}]}]},
    }))
    assert hr.install_muse_hooks(preserved) is True
    pdata = json.loads(preserved.read_text())
    assert pdata["tui"] == {"theme": "dark"}
    assert pdata["hooks"]["Stop"][0]["hooks"][0]["command"] == "user-hook"
    result["preserved"] = True

    bad = Path(td) / "bad.json"
    bad.write_text("broken JSON")
    try:
        hr.install_muse_hooks(bad)
    except ValueError:
        pass
    else:
        raise AssertionError("malformed Muse settings were not refused")
    assert bad.read_text() == "broken JSON"
    result["bad_unchanged"] = True

assert mr._wants_sse([]) is True
assert mr._wants_sse(["--yolo"]) is True
assert mr._wants_sse(["exec", "hello"]) is False
assert mr._wants_sse(["--version"]) is False
assert mr._wants_sse(["sessions", "--json"]) is False
result["sse_gating"] = True
print(json.dumps(result, sort_keys=True))
'''
    env = dict(os.environ)
    env["PYTHONPATH"] = str(extract) + os.pathsep + env.get("PYTHONPATH", "")
    r = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, env=env, timeout=30)
    detail = (r.stdout or r.stderr).strip()[-500:]
    check("positive: shipped installer writes valid idempotent hooks and preserves user settings",
          r.returncode == 0 and '"hooks_valid": true' in r.stdout and '"preserved": true' in r.stdout,
          detail)
    check("negative: shipped installer refuses malformed settings without overwriting them",
          r.returncode == 0 and '"bad_unchanged": true' in r.stdout, detail)
    check("positive/negative: interactive launches use SSE; exec/info invocations do not",
          r.returncode == 0 and '"sse_gating": true' in r.stdout, detail)

sys.exit(1 if failed else 0)
