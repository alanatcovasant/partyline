"""Post-deploy check: a person confirms with a passkey instead of pasting a decision key (#142).

    python scripts/validate_passkeys.py [profile] [app-url]

Requirements: as validate_decision_makers.py. A local app must run with DATABRICKS_APP_NAME and DATABRICKS_APP_URL
set to its own address, or it has no sign-in to test.

Positive: the app offers a passkey for its own web address and insists on fingerprint, face or PIN; a session
answers a decision. Negative: a forged device response, an expired session, another person's session and a made-up
one are refused.
It never sets up a passkey, because that would be for the login that runs it. The session is written straight to the
database for a made-up person. The full exchange is covered by tests/test_passkeys.py. Prints PASS/FAIL per case,
exits non-zero on any failure, and removes what it made; its `zz_` seats stay registered.
"""
import json
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
PROFILE = sys.argv[1] if len(sys.argv) > 1 else "dev-eastus2"
URL = (sys.argv[2] if len(sys.argv) > 2 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
os.environ["DATABRICKS_CONFIG_PROFILE"] = PROFILE
LOCAL = URL.startswith(("http://localhost", "http://127."))
if LOCAL and not os.getenv("PARTYLINE_PG_CONNINFO"):
    sys.exit("a local app needs PARTYLINE_PG_CONNINFO, or the role would be granted in the deployed database")
REPO, AGENT = "zz/passkeys-validate", "zz_passkey_agent"
PERSON, OTHER = "zz_passkey@example.invalid", "zz_passkey_other@example.invalid"
failed = 0


def check(name, ok, detail=""):
    global failed
    print(("PASS" if ok else "FAIL") + f": {name}" + (f"  [{detail}]" if detail and not ok else ""), flush=True)
    failed += not ok


def token():
    if LOCAL or os.getenv("PARTYLINE_TOKEN"):
        return os.getenv("PARTYLINE_TOKEN")
    out = subprocess.run(["databricks", "auth", "token", "-p", PROFILE], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)["access_token"]


TOKEN = token()


def call(method, path, body=None, key=None):
    req = urllib.request.Request(URL + path, method=method, data=json.dumps(body).encode() if body is not None else None)
    for name, value in (("Content-Type", "application/json"), ("X-Partyline-Decision-Key", key),
                        ("X-Forwarded-Email", LOCAL and PERSON),
                        ("Authorization", TOKEN and f"Bearer {TOKEN}")):
        if value:
            req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


import decision_makers  # noqa: E402
from app import deciders, passkeys  # noqa: E402

s, mine = call("GET", "/api/people/me")
check("the passkey routes are deployed", s == 200 and "passkeys" in mine, f"{s} {str(mine)[:200]}")
if failed:
    print("\nRESULT: FAIL")
    sys.exit(1)

purge = "/api/questions?" + urllib.parse.urlencode({"repo": REPO})
conn = decision_makers.connect()
conn.autocommit = True


def session(person, minutes):
    value = passkeys.SESSION_PREFIX + "zz-validator-" + os.urandom(16).hex()
    conn.execute("INSERT INTO person_sessions (token_hash, person, expires_at) VALUES (%s, %s, now() + make_interval(mins => %s))",
                 (passkeys._hash(value), person, minutes))
    return value


def answer(question, proof=None):
    return call("POST", f"/api/questions/{question}/answer", {"agent_id": PERSON, "choice": 1}, proof)


try:
    call("DELETE", purge)
    for seat, repo in ((AGENT, REPO), (PERSON, "dashboard"), (OTHER, "dashboard")):
        s, r = call("POST", "/api/agents", {"agent_id": seat, "owner": "validate", "repo": repo})
        check(f"fixture: register {seat}", s == 200, f"{s} {r}")
        if seat != AGENT:
            deciders.grant(conn, seat)

    caller = call("GET", "/api/people/me")[1]
    before = len(caller["passkeys"])
    s, begun = call("POST", "/api/passkeys/start", {})
    if caller["decision_maker"]:
        check("POS: the app starts a passkey confirmation", s == 200 and begun["kind"] == ("login" if before else "register"), f"{s} {begun}")
        o = begun["options"] if s == 200 else {}
        host = urllib.parse.urlsplit(URL).hostname
        site = o.get("rpId") or o.get("rp", {}).get("id")
        check("POS: for its own web address", site == host, f"{site} is not {host}")
        check("POS: and insists on fingerprint, face or PIN",
              (o.get("userVerification") or o.get("authenticatorSelection", {}).get("userVerification")) == "required", str(o)[:300])
        client = passkeys.bytes_to_base64url(json.dumps({"type": "webauthn.get", "challenge": o.get("challenge"), "origin": URL}).encode())
        forged = {"id": "AAAA", "rawId": "AAAA", "type": "public-key", "response": {
            "clientDataJSON": client, "attestationObject": "AAAA", "authenticatorData": "AAAA", "signature": "AAAA"}}
        s, r = call("POST", "/api/passkeys/finish", {"credential": forged})
        check("NEG: a forged device response is refused", s == 403, f"{s} {r}")
    else:
        check("NEG: a login without the role cannot start one", s == 403, f"{s} {begun}")
    check("NEG: and no passkey was added", len(call("GET", "/api/people/me")[1]["passkeys"]) == before)

    s, asked = call("POST", "/api/questions", {
        "agent_id": AGENT, "question": "validator: ship it?", "options": ["Yes", "No"], "detail": "Only a test",
        "recommendation": "Yes", "justification": "A test", "recipient": PERSON, "mentions": [], "repo": REPO,
        "needs_decision": True})
    check("fixture: ask for a decision", s == 200, f"{s} {asked}")
    for what, proof in (("no proof", None), ("a made-up session", passkeys.SESSION_PREFIX + "x"),
                        ("an expired session", session(PERSON, -1)), ("another person's session", session(OTHER, 5))):
        s, r = answer(asked["id"], proof)
        check(f"NEG: {what} cannot answer", s == 403, f"{s} {r}")
    s, r = answer(asked["id"], session(PERSON, 5))
    check("POS: the person's session answers", s == 200 and r["closed_by"] == PERSON, f"{s} {r}")
finally:
    for person in (PERSON, OTHER):
        deciders.revoke(conn, person)
    conn.close()
    call("DELETE", purge)
    left, roles = call("GET", purge)[1], call("GET", "/api/decision-makers")[1]
    check("cleanup: no question or test role is left", left == [] and not {PERSON, OTHER} & set(roles), str(left)[:200])
    print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
