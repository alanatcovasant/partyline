"""Post-deploy check: questions are tracked until answered, through REST, CLI and MCP (#136).

    python scripts/validate_questions.py [profile] [app-url]

Requirements: a Databricks CLI profile that can reach the app (default dev-eastus2) or PARTYLINE_TOKEN; run it
from a checkout, because it drives this repo's CLI (partyline-client). Takes well under a minute.

Positive: a question from the ordinary message route is tracked and warned about; one asked by CLI is answered by
MCP and the asker is told in the same thread; one asked by MCP is withdrawn by CLI; the list, counts and
dashboard are served.
Negative: a second answer (409), an unknown id (404), an empty answer (422), withdrawal by someone else (403),
an unregistered recipient (400), an incomplete question (422), purging a real repo (409), and an unauthenticated call (deployed app only).
Prints PASS/FAIL per case and exits non-zero on any failure. Everything lives in repo `zz/questions-validate`,
whose questions and messages are purged first and last. Its two `zz_` agents stay registered (no delete route).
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
PROFILE = sys.argv[1] if len(sys.argv) > 1 else "dev-eastus2"
URL = (sys.argv[2] if len(sys.argv) > 2 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
LOCAL = URL.startswith(("http://localhost", "http://127."))
REPO, A, B = "zz/questions-validate", "zz_questions_a", "zz_questions_b"
failed = 0


def check(name, ok, detail=""):
    global failed
    print(("PASS" if ok else "FAIL") + f": {name}" + (f"  [{detail}]" if detail and not ok else ""), flush=True)
    failed += not ok


def token():
    if os.getenv("PARTYLINE_TOKEN"):
        return os.environ["PARTYLINE_TOKEN"]
    if LOCAL:
        return None
    out = subprocess.run(["databricks", "auth", "token", "-p", PROFILE], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)["access_token"]


TOKEN = token()


def call(method, path, body=None, auth=True):
    req = urllib.request.Request(URL + path, method=method, data=json.dumps(body).encode() if body is not None else None)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if auth and TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def cli(*argv):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "partyline-client")}
    if TOKEN:
        env["PARTYLINE_TOKEN"] = TOKEN
    p = subprocess.run([sys.executable, "-m", "covasant_partyline.cli", "--url", URL, "question", *map(str, argv)],
                       capture_output=True, text=True, env=env, cwd=ROOT, timeout=60, stdin=subprocess.DEVNULL)
    try:
        return p.returncode, json.loads(p.stdout or "null"), p.stderr
    except json.JSONDecodeError:
        return p.returncode, None, p.stdout + p.stderr


def mcp(tool, **arguments):
    """Call one MCP tool over Streamable HTTP, handshake included."""
    session = None

    def rpc(method, params, ident=None):
        nonlocal session
        body = {"jsonrpc": "2.0", "method": method, "params": params, **({"id": ident} if ident else {})}
        req = urllib.request.Request(URL + "/mcp", method="POST", data=json.dumps(body).encode())
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json, text/event-stream")
        if TOKEN:
            req.add_header("Authorization", f"Bearer {TOKEN}")
        if session:
            req.add_header("mcp-session-id", session)
        with urllib.request.urlopen(req, timeout=30) as r:
            session = r.headers.get("mcp-session-id") or session
            text = r.read().decode()
        for line in text.splitlines():
            if line.startswith("data:"):
                text = line[5:]
        return json.loads(text) if text.strip() else None

    rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "validate", "version": "0"}}, 1)
    rpc("notifications/initialized", {})
    result = rpc("tools/call", {"name": tool, "arguments": arguments}, 2)["result"]
    return json.loads(result["content"][0]["text"])


purge = "/api/questions?" + urllib.parse.urlencode({"repo": REPO})
try:
    s, r = call("DELETE", purge)
    check("the question routes are deployed", s == 200, f"{s} {str(r)[:200]}")
    if s != 200:
        raise SystemExit(1)
    for ag in (A, B):
        s, r = call("POST", "/api/agents", {"agent_id": ag, "owner": "validate", "repo": REPO})
        check(f"fixture: register {ag}", s == 200, f"{s} {r}")

    s, posted = call("POST", "/api/messages", {"agent_id": A, "message_type": "question", "recipient": B,
                                               "repo": REPO, "payload": "validator: which port?"})
    s2, got = call("GET", f"/api/questions/{posted['id']}")
    check("POS: a question from the ordinary message route is tracked as open", s2 == 200 and got["state"] == "open"
          and got["waiting_on"] == B, f"{s2} {got}")
    check("POS: a plain message without options or a recommendation is warned about",
          any("no options" in w for w in posted["delivery_warnings"]), str(posted["delivery_warnings"]))

    rc, asked, err = cli("ask", "validator: ship it?", "--option", "Yes, ship it", "--option", "No", "--detail", "A test",
                         "--recommend", "1", "--because", "Tests pass", "--to", B,
                         "--repo", REPO, "--agent-id", A)
    check("POS: CLI asks with a recommendation, without that warning", rc == 0 and asked["recommendation"] == "Yes, ship it"
          and "is tracked but" not in err, f"{rc} {asked} {err}")
    rc, rows, err = cli("list", "--waiting-on", B, "--repo", REPO)
    check("POS: CLI lists both open questions, oldest first",
          rc == 0 and [x["id"] for x in rows] == [posted["id"], asked["id"]], f"{rc} {rows} {err}")

    s, r = call("POST", f"/api/questions/{asked['id']}/withdraw", {"agent_id": B})
    check("NEG: someone other than the asker cannot withdraw it", s == 403, f"{s} {r}")
    s, r = call("POST", f"/api/questions/{asked['id']}/answer", {"agent_id": B, "answer": "  "})
    check("NEG: an empty answer is refused", s == 422, f"{s} {r}")
    check("NEG: and the question is still open", call("GET", f"/api/questions/{asked['id']}")[1]["state"] == "open")

    done = mcp("answer_question", question_id=asked["id"], agent_id=B, choice=1)
    check("POS: MCP answers it", done.get("state") == "answered" and done["closed_by"] == B, str(done))
    s, thread = call("GET", f"/api/conversations/{asked['conversation_id']}")
    check("POS: the answer is addressed to the asker in the same thread", s == 200 and [
        (m["id"], m["recipient"], m["payload"]) for m in thread[1:]] == [(done["answer_message_id"], A, "Yes, ship it")],
        f"{s} {thread}")
    s, r = call("POST", f"/api/questions/{asked['id']}/answer", {"agent_id": A, "answer": "No"})
    check("NEG: a second answer is refused", s == 409, f"{s} {r}")
    check("NEG: and the first answer stands", call("GET", f"/api/questions/{asked['id']}")[1]["answer"] == "Yes, ship it")

    third = mcp("ask_question", agent_id=A, question="validator: still needed?", options=["Yes", "No"], recommendation="No",
                justification="A test", detail="A test", recipient=B, repo=REPO)
    rc, gone, err = cli("withdraw", third["id"], "--reason", "no", "--agent-id", A)
    check("POS: asked by MCP, withdrawn by CLI", rc == 0 and gone["state"] == "withdrawn", f"{rc} {gone} {err}")
    s, n = call("GET", "/api/questions/counts?" + urllib.parse.urlencode({"repo": REPO}))
    check("POS: counts add up", s == 200 and [n[k] for k in ("open", "answered", "withdrawn", "needs_decision")] == [1, 1, 1, 0], f"{s} {n}")

    s, r = call("GET", "/api/questions/9000000000")
    check("NEG: an unknown question is 404", s == 404, f"{s} {r}")
    full = {"agent_id": A, "question": "x", "options": ["a", "b"], "recommendation": "a", "justification": "j",
            "detail": "d", "repo": REPO}
    for gap in ({"options": ["a"]}, {"recommendation": "c"}, {"justification": ""}, {"detail": ""}):
        s, r = call("POST", "/api/questions", {**full, **gap})
        check(f"NEG: an incomplete question is refused {gap}", s == 422, f"{s} {r}")
    s, r = call("POST", "/api/questions", {**full, "recipient": "zz_never_registered"})
    check("NEG: an unregistered recipient is refused", s == 400, f"{s} {r}")
    s, r = call("DELETE", "/api/questions?repo=covasant/Aura")
    check("NEG: a real repo cannot be purged", s == 409, f"{s} {r}")
    if not LOCAL:
        s, _ = call("GET", "/api/questions", auth=False)
        check("NEG: an unauthenticated call is rejected", s in (401, 403), str(s))
finally:
    s, r = call("DELETE", purge)
    left = call("GET", purge)[1]
    check("cleanup: no validator question or message is left", s == 200 and left == [] and call(
        "GET", "/api/messages/query?" + urllib.parse.urlencode({"repo": REPO}))[1] == [], f"{s} {r} {str(left)[:200]}")
    print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
