"""Post-deploy check: an issue's assignee sees the questions about it, and gets no authority from that (#155, step 1).

    python scripts/validate_assignee_questions.py [profile] [app-url]

Requirements: as validate_decision_makers.py. The database owner's login makes one temporary admin and decision maker;
everything after that goes through the app. The issue is a row in a `zz/` test queue, so GitHub is not touched.

Positive: an admin links a GitHub login through the API and the CLI, the linked person then finds a question about an issue
assigned to that login, and a decision maker can still answer the decision.
Negative: nothing is shown before the link, for another issue, or after unlinking; the assignee cannot answer a decision;
and linking is refused for a decision maker who is not an admin, a wrong key, an agent and a login that is taken, and is only a request without proof.
The browser notification is checked by validate_decision_notifications.py.
Prints PASS/FAIL per case, exits non-zero on any failure, and removes its roles, link, requests, questions, messages and
issue; its `zz_` seats stay registered. Real admins are briefly notified of the test request; that message is deleted.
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
REPO = "zz/assignee-validate"
CHIEF, BOSS, AGENT, ANN = SEATS = ["zz_asg_chief", "zz_asg_boss", "zz_asg_agent", "zz_asg_ann"]
LOGIN, ISSUE = "zz-asg-ann", f"{REPO}#1"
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
                        ("Authorization", TOKEN and f"Bearer {TOKEN}")):
        if value:
            req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


s, r = call("GET", "/api/roles")
check("linking GitHub logins is deployed", s == 200 and "github" in r, f"{s} {str(r)[:200]}")
if failed:
    print("\nRESULT: FAIL")
    sys.exit(1)

import decision_makers  # noqa: E402  (after the route check, so an old deployment fails without touching the database)
from app import deciders  # noqa: E402


def link(by=CHIEF, key=None, action="link_github", seat=ANN):
    return call("POST", "/api/roles/changes", {"agent_id": by, "action": action, "seat": seat, "github_login": LOGIN}, key)


def linked():
    return [x["person"] for x in call("GET", "/api/roles")[1]["github"] if x["login"] == LOGIN]


def cli(*argv, key):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PARTYLINE_")}
    env |= {"PYTHONPATH": str(ROOT / "partyline-client"), "PARTYLINE_DECISION_KEY": key, **({"PARTYLINE_TOKEN": TOKEN} if TOKEN else {})}
    done = subprocess.run([sys.executable, "-m", "covasant_partyline.cli", "--url", URL, *argv, "--agent-id", CHIEF], env=env,
                          cwd="/", stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    return done.returncode, done.stdout + done.stderr


def ask(text, issue, **change):
    s, r = call("POST", "/api/questions", {
        "agent_id": AGENT, "question": text, "options": ["Yes", "No"], "detail": "Only a test", "recommendation": "Yes",
        "justification": "A test", "recipient": BOSS, "repo": REPO, "issue_ref": issue, **change})
    check(f"fixture: ask {text}", s == 200, f"{s} {r}")
    return r["id"] if s == 200 else None


def mine():
    return {x["id"] for x in call("GET", "/api/questions?" + urllib.parse.urlencode({"repo": REPO, "waiting_on": ANN}))[1]}


def answer(who, question, key=None):
    return call("POST", f"/api/questions/{question}/answer", {"agent_id": who, "choice": 1}, key)


purge = urllib.parse.urlencode({"repo": REPO})
conn = decision_makers.connect()
conn.autocommit = True


def clean():
    for seat in SEATS:
        deciders.revoke(conn, seat)
    conn.execute("DELETE FROM github_logins WHERE login = %s", (LOGIN,))
    conn.execute("DELETE FROM role_changes WHERE seat = ANY(%s) OR requested_by = ANY(%s)", (SEATS, SEATS))
    call("DELETE", "/api/questions?" + purge)
    call("DELETE", "/api/queue?" + purge)
    conn.execute("DELETE FROM messages WHERE agent_id = ANY(%s) AND summary LIKE 'Role request %%'", (SEATS,))


try:
    for seat in SEATS:
        s, r = call("POST", "/api/agents", {"agent_id": seat, "owner": "validate", "repo": "dashboard" if seat == ANN else REPO})
        check(f"fixture: register {seat}", s == 200, f"{s} {r}")
    clean()
    chief, boss = deciders.grant(conn, CHIEF, "admin"), deciders.grant(conn, BOSS)
    s, r = call("POST", "/api/queue/sync", {"agent_id": AGENT, "repo": REPO, "viewer": "validate", "issues": [
        {"number": 1, "title": "validate", "assignees": [LOGIN]}, {"number": 2, "title": "validate", "assignees": []}]})
    check("fixture: an issue assigned to the login", s == 200, f"{s} {r}")
    question, other = ask("validator: which port?", ISSUE), ask("validator: other issue?", f"{REPO}#2")
    decision = ask("validator: ship it?", ISSUE, needs_decision=True)

    check("NEG: before the link the person is shown nothing", mine() == set(), str(mine()))
    s, r = link(BOSS, boss)
    check("NEG: a decision maker who is not an admin cannot link", s == 403 and not linked(), f"{s} {r}")
    s, r = link(key="pldk_wrong")
    check("NEG: a wrong key cannot link", s == 403 and not linked(), f"{s} {r}")
    s, r = link(AGENT)
    check("NEG: without proof it is only a request", s == 200 and r["state"] == "open" and not linked(), f"{s} {r}")
    s, r = link(key=chief, seat=AGENT)
    check("NEG: an agent cannot be given a login", s == 409 and not linked(), f"{s} {r}")

    s, r = link(key=chief)
    check("POS: API: an admin links the login", s == 200 and linked() == [ANN], f"{s} {r}")
    check("POS: the assignee finds the question and the decision about their issue", mine() == {question, decision}, str(mine()))
    check("NEG: and not the one about another issue", other not in mine())
    s, r = link(key=chief)
    check("NEG: a login that is taken cannot be linked again", s == 409, f"{s} {r}")
    s, r = answer(ANN, decision)
    check("NEG: the assignee cannot answer the decision", s == 403, f"{s} {r}")
    s, r = answer(BOSS, decision, boss)
    check("POS: a decision maker still can", s == 200 and r["state"] == "answered", f"{s} {r}")

    rc, out = cli("role", "unlink-github", LOGIN, ANN, key=chief)
    check("POS: CLI: an admin unlinks it", rc == 0 and not linked(), out[-300:])
    check("NEG: after that the person is shown nothing", mine() == set(), str(mine()))
    rc, out = cli("role", "link-github", LOGIN, ANN, key=chief)
    check("POS: CLI: and links it again", rc == 0 and linked() == [ANN], out[-300:])
    logged = [x["action"] for x in call("GET", "/api/roles/log")[1] if x["github_login"] == LOGIN]
    check("POS: every change is in the log", logged == ["link_github", "unlink_github", "link_github"], str(logged))
except Exception as exc:  # a crash is a failure, and must not end in RESULT: PASS
    check("the run finished", False, f"{type(exc).__name__}: {str(exc)[:300]}")
finally:
    clean()
    check("cleanup: no test link or role is left", not linked() and not [
        h for h in call("GET", "/api/roles")[1]["holders"] if h["agent_id"] in SEATS])
    conn.close()
    print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
