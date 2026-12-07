"""Post-deploy check: every plugin skill is hosted at /skills/<name>.md.

    python scripts/validate_skills_hosting.py [profile] [app-url]

Positive: /skills/using-partyline.md and /skills/partyline-sprint-ops.md are served as
markdown with their expected content markers. Negative: an unknown skill name and a
malformed name both return 404 (not the SPA fallback HTML). Prints PASS/FAIL; exits
non-zero on any failure.
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

PROFILE = sys.argv[1] if len(sys.argv) > 1 else "dev-eastus2"
URL = (sys.argv[2] if len(sys.argv) > 2 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
failed = 0


def check(name, ok, detail=""):
    global failed
    print(("PASS" if ok else "FAIL") + f": {name}" + (f"  [{detail}]" if detail and not ok else ""))
    failed += not ok


def token():
    if os.getenv("PARTYLINE_TOKEN"):
        return os.environ["PARTYLINE_TOKEN"]
    if URL.startswith("http://localhost") or URL.startswith("http://127."):
        return None
    out = subprocess.run(["databricks", "auth", "token", "-p", PROFILE], capture_output=True, text=True, check=True).stdout
    return json.loads(out)["access_token"]


TOKEN = token()


def call(path):
    req = urllib.request.Request(URL + path)
    if TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, "", e.read().decode(errors="replace")


EXPECTED = {
    "using-partyline": ("work next", "claim", "register"),
    "partyline-sprint-ops": ("work next", "seed", "origin", "enrolled"),
}
for name, markers in EXPECTED.items():
    s, ct, body = call(f"/skills/{name}.md")
    check(f"POSITIVE: /skills/{name}.md served as markdown", s == 200 and "markdown" in ct, f"{s} {ct}")
    missing = [m for m in markers if m not in body]
    check(f"POSITIVE: /skills/{name}.md carries expected content", s == 200 and not missing,
          f"missing: {missing}" if missing else f"{len(body)} bytes")

s, ct, body = call("/skills/does-not-exist.md")
check("NEGATIVE: unknown skill name is 404, not SPA HTML", s == 404 and "<html" not in body.lower(), str(s))

s, ct, body = call("/skills/BAD_NAME.md")
check("NEGATIVE: malformed skill name is refused", s == 404, str(s))

s, ct, body = call("/skills/..%2F..%2Fetc%2Fpasswd.md")
check("NEGATIVE: path traversal is refused", s in (400, 404, 422), str(s))

print("\n" + ("ALL CHECKS PASSED" if not failed else f"{failed} CHECK(S) FAILED"))
sys.exit(1 if failed else 0)
