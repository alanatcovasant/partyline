"""Check pluggable server auth enforcement (#117).

    python scripts/validate_server_auth.py
"""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "covasant-partyline"))

from app import server_auth  # noqa: E402
from app.config import ConfigInvalid  # noqa: E402

failed = 0


def check(name, ok, detail=""):
    global failed
    print(("PASS" if ok else "FAIL") + f": {name}" + (f"  [{detail}]" if detail and not ok else ""), flush=True)
    failed += not ok


try:
    server_auth.resolve_auth_mode({"PARTYLINE_AUTH_MODE": "bearer"})
    check("bearer without tokens fails closed", False)
except ConfigInvalid:
    check("bearer without tokens fails closed", True)

env = {"PARTYLINE_AUTH_MODE": "bearer", "PARTYLINE_API_TOKENS": "tok_a"}
check("health exempted", server_auth.check_request("/api/health", {}, env) is None)
check("webhook exempted", server_auth.check_request("/api/webhooks/github", {}, env) is None)
check("unauthenticated /api/agents refused (401)", server_auth.check_request("/api/agents", {}, env).status_code == 401)
check("wrong token refused (401)", server_auth.check_request("/mcp", {"authorization": "Bearer bad"}, env).status_code == 401)
check("valid token accepted", server_auth.check_request("/api/agents", {"authorization": "Bearer tok_a"}, env) is None)

print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
