"""Post-deploy release check for OpenCode support (`opencode-pl`).

    python scripts/validate_opencode_pl.py [profile] [app-url] [wheel-path]

Positive cases: the shipped wheel exposes `opencode-pl` and the helper/plugin modules;
the installer writes a syntactically valid OpenCode plugin beside user plugins; the
Omnigent attach row points at `opencode-pl`; the plugin contains session and SSE wake
wiring. Negative cases: the installer updates only `partyline.js` (a user plugin is
untouched) and helper `mark` ignores non-numeric ids. Prints PASS/FAIL; exits non-zero
on any failure.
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
        check("positive: wheel exposes opencode-pl console script",
              "opencode-pl = covasant_partyline.harness_runner:launch_opencode" in eps)
        check("positive: wheel ships OpenCode helper and plugin renderer",
              "covasant_partyline/opencode_hook.py" in names
              and "covasant_partyline/opencode_plugin.py" in names)
        extract = Path(td) / "wheel"
        z.extractall(extract)

    probe = r'''
import json
import tempfile
from pathlib import Path

from covasant_partyline import check_unread, cli, harness_runner as hr, omni_runner as omni, opencode_hook

result = {}
with tempfile.TemporaryDirectory() as td:
    plugins = Path(td) / "plugins"
    plugins.mkdir()
    user_plugin = plugins / "user.js"
    user_plugin.write_text("export const Mine = async () => ({});\n")
    target = plugins / "partyline.js"
    assert hr.install_opencode_hooks(target) is True
    assert hr.install_opencode_hooks(target) is False
    text = target.read_text()
    for needle in (
        "export const PartylinePlugin",
        "server: PartylinePlugin",
        "session.created",
        "session.idle",
        "covasant_partyline.opencode_hook",
        "client.session.prompt",
        "spawn(PYTHON",
    ):
        assert needle in text, needle
    assert user_plugin.read_text() == "export const Mine = async () => ({});\n"
    result["plugin_valid"] = True

    check_unread.SEEN_DIR = Path(td) / "seen"
    cli._load_config = lambda: {"agentId": "me_1"}
    cli.resolve_agent_id = lambda *a, **k: "me_1"
    opencode_hook._mark(["5", "not-an-id", "7"])
    assert check_unread._unseen("me_1", [{"id": 5}, {"id": 6}, {"id": 7}, {"id": "not-an-id"}]) == [
        {"id": 6}, {"id": "not-an-id"}]
    result["bad_ids_ignored"] = True

def which(name):
    return {"omnigent": "/bin/omnigent", "opencode-pl": "/bin/opencode-pl"}.get(name)
plan = omni.prepare(["opencode"], which)
env = dict(plan.env_updates)
assert env["OMNIGENT_OPENCODE_PATH"] == "/bin/opencode-pl"
assert plan.hooks == "opencode" and plan.watch is False
result["omni_attach"] = True
print(json.dumps(result, sort_keys=True))
'''
    env = dict(os.environ)
    env["PYTHONPATH"] = str(extract) + os.pathsep + env.get("PYTHONPATH", "")
    r = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, env=env, timeout=30)
    detail = (r.stdout or r.stderr).strip()[-600:]
    check("positive: installer writes the OpenCode plugin and preserves user plugins",
          r.returncode == 0 and '"plugin_valid": true' in r.stdout, detail)
    check("negative: helper mark ignores malformed message ids",
          r.returncode == 0 and '"bad_ids_ignored": true' in r.stdout, detail)
    check("positive: omni-pl attaches OpenCode to opencode-pl",
          r.returncode == 0 and '"omni_attach": true' in r.stdout, detail)

    node = subprocess.run(["bash", "-lc", "command -v node"], capture_output=True, text=True)
    if node.returncode == 0:
        plugin_path = Path(td) / "partyline.js"
        # Re-render the plugin via a tiny Python call inside the extracted wheel.
        rr = subprocess.run(
            [sys.executable, "-c", "from covasant_partyline.opencode_plugin import render; print(render('/venv/bin/python'))"],
            capture_output=True, text=True, env=env, timeout=30)
        plugin_path.write_text(rr.stdout)
        nr = subprocess.run(["node", "--check", str(plugin_path)], capture_output=True, text=True, timeout=30)
        check("positive: generated plugin parses as JavaScript", nr.returncode == 0,
              (nr.stderr or nr.stdout).strip()[-300:])

sys.exit(1 if failed else 0)
