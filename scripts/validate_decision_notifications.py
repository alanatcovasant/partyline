"""Post-deploy check: the dashboard raises a browser notification when a new decision waits on you (#152).

    uv run --no-project --python .venv/bin/python --with playwright==1.63.0 --with-requirements \
        covasant-partyline/requirements.txt python scripts/validate_decision_notifications.py [profile] [app-url]

Requirements: as validate_decision_makers.py, plus playwright and its Chromium (`playwright install chromium`).
Takes under a minute.

Opens the real dashboard in headless Chromium, signed in as the temporary decision maker `zz_notify_boss`: only the
answer to "who am I" is replaced, everything else is the live app. It reads the notifications the browser really holds.
Positive: alerts are on by default; a decision maker is asked for permission at their first click, once; switching
on shows a confirmation; a new decision gives one notification with the question and the asker;
the click opens the Questions tab.
Negative: nothing for a decision that was already waiting, an ordinary question, a decision for someone else, a second
message after the decision, or once switched off;
nobody but a decision maker is asked for permission; a browser that blocks notifications says so and stays off.
Prints PASS/FAIL per case and exits non-zero on any failure. The questions are addressed to `zz_` decision makers by
name, so real people are not notified. Roles and questions are removed; the `zz_` seats stay registered.
"""
import json
import os
import pathlib
import subprocess
import sys
import time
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
REPO = "zz/notify-validate"
BOSS, OTHER, AGENT = SEATS = ["zz_notify_boss", "zz_notify_other", "zz_notify_agent"]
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
AUTH = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}


def call(method, path, body=None):
    req = urllib.request.Request(URL + path, method=method, headers={"Content-Type": "application/json", **AUTH},
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def ask(text, **change):
    s, r = call("POST", "/api/questions", {
        "agent_id": AGENT, "question": text, "options": ["Yes", "No"], "detail": "Only a test", "recommendation": "Yes",
        "justification": "A test", "recipient": BOSS, "repo": REPO, "needs_decision": True, **change})
    if s != 200:
        raise SystemExit(f"FAIL: a question can be asked  [{s} {r}]")
    return r["id"]


try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sys.exit("FAIL: this check needs playwright; see the command at the top of this file")

import decision_makers  # noqa: E402
from app import deciders  # noqa: E402

SWITCH = "button:has-text('Decision alerts')"
HELD = """async () => (await (await navigator.serviceWorker.ready).getNotifications())
          .map((n) => ({title: n.title, body: n.body, tag: n.tag}))"""
purge = "/api/questions?" + urllib.parse.urlencode({"repo": REPO})


# A browser whose user has not chosen yet: headless Chromium cannot show the question, so count it and answer no.
UNDECIDED = """window.asked = 0; let answer = "default";
Object.defineProperty(Notification, "permission", {get: () => answer});
Notification.requestPermission = async () => { window.asked++; return (answer = "denied"); };"""


def dashboard(browser, permissions, decides=True, script=None):
    context = browser.new_context(permissions=permissions)
    if script:
        context.add_init_script(script)

    def signed_in(route):
        headers = {**route.request.headers, **AUTH}
        if urllib.parse.urlsplit(route.request.url).path == "/api/people/me":
            return route.fulfill(json={"person": BOSS, "names": [], "decision_maker": decides, "admin": False, "passkeys": []})
        return route.continue_(headers=headers)

    context.route(URL + "/**", signed_in)  # the token goes to this app only
    page = context.new_page()
    page.goto(URL + "/?view=dashboard&tab=stream")
    return page


def decisions(page):
    return [n for n in page.evaluate(HELD) if n["tag"].startswith("partyline-decision")]


def wait_for(page, n, seconds=15):
    end = time.monotonic() + seconds
    while len(decisions(page)) < n and time.monotonic() < end:
        page.wait_for_timeout(250)
    return decisions(page)


conn = decision_makers.connect()
conn.autocommit = True
try:
    call("DELETE", purge)
    for seat in SEATS:
        s, r = call("POST", "/api/agents", {"agent_id": seat, "owner": "validate", "repo": REPO})
        check(f"fixture: register {seat}", s == 200, f"{s} {r}")
    for seat in (BOSS, OTHER):
        deciders.grant(conn, seat)
    ask("validator: already waiting?")

    with sync_playwright() as p:
        # The full Chromium: the stripped headless shell has no notification support.
        browser = p.chromium.launch(channel="chromium")
        page = dashboard(browser, ["notifications"])
        page.wait_for_selector(".kpi-ribbon", timeout=30000)  # the dashboard itself; without it nothing below means anything
        try:
            page.wait_for_selector(SWITCH, timeout=8000)
        except Exception:
            check("the dashboard has the switch for decision alerts", False, "the page loaded without it, so it is not deployed")
            raise SystemExit(1)
        check("POS: alerts are on by default", page.get_attribute(SWITCH, "aria-pressed") == "true")
        page.click(SWITCH)
        page.wait_for_selector(SWITCH + "[aria-pressed=false]")
        page.reload()
        page.wait_for_selector(SWITCH, timeout=30000)
        check("NEG: switched off stays off after a reload", page.get_attribute(SWITCH, "aria-pressed") == "false")
        page.click(SWITCH)
        page.wait_for_selector(SWITCH + "[aria-pressed=true]", timeout=15000)
        check("POS: switching on shows a confirmation", [n["tag"] for n in page.evaluate(HELD)] == ["partyline-on"])
        page.wait_for_timeout(3000)  # the first look at what is already waiting
        check("NEG: nothing for a decision that was already waiting", decisions(page) == [], str(decisions(page)))

        ask("validator: ordinary question?", needs_decision=False)
        ask("validator: for someone else?", recipient=OTHER)
        page.wait_for_timeout(4000)
        check("NEG: nothing for an ordinary question or someone else's decision", decisions(page) == [], str(decisions(page)))

        new = ask("validator: ship it?")
        got = wait_for(page, 1)
        check("POS: a new decision gives one notification with the question and the asker",
              got == [{"title": "Partyline needs your decision", "body": f"validator: ship it?\nAsked by {AGENT}",
                       "tag": f"partyline-decision-{new}"}], str(got))
        # Playwright cannot click a system notification, so run the worker's own handler with the real one.
        worker = page.context.service_workers[0]
        worker.evaluate("""async () => {
            const [n] = (await self.registration.getNotifications()).filter((x) => x.tag.startsWith("partyline-decision"));
            self.dispatchEvent(new NotificationEvent("notificationclick", {notification: n}));
        }""")
        try:
            page.wait_for_url("**tab=questions**", timeout=8000)
        except Exception:
            pass
        check("POS: clicking it opens the Questions tab", "tab=questions" in page.url, page.url)
        page.wait_for_timeout(500)
        ask("validator: another ordinary one?", needs_decision=False)
        page.wait_for_timeout(3000)
        check("NEG: the same decision is not announced again", decisions(page) == [], str(decisions(page)))

        page.click(SWITCH)
        page.wait_for_selector(SWITCH + "[aria-pressed=false]")
        ask("validator: while switched off?")
        page.wait_for_timeout(4000)
        check("NEG: nothing once switched off", decisions(page) == [], str(decisions(page)))

        blocked = dashboard(browser, [])
        blocked.wait_for_selector(SWITCH, timeout=20000)
        blocked.click(SWITCH)
        blocked.wait_for_selector("header [role=alert]", timeout=10000)
        check("NEG: a browser that blocks notifications says so and stays off",
              "blocks notifications" in blocked.inner_text("header [role=alert]")
              and blocked.get_attribute(SWITCH, "aria-pressed") == "false")

        for decides, name in ((True, "POS: a decision maker is asked for permission at the first click, and only once"),
                              (False, "NEG: nobody else is asked")):
            new_here = dashboard(browser, [], decides, UNDECIDED)
            new_here.wait_for_selector(SWITCH, timeout=30000)
            before = new_here.evaluate("window.asked")
            for tab in ("Questions", "Sprint Ledger"):
                new_here.click(f".sub-tabs button:has-text('{tab}')")
                new_here.wait_for_timeout(500)
            count = new_here.evaluate("window.asked")
            check(name, (before, count) == (0, int(decides)), f"before the click {before}, after two clicks {count}")
        browser.close()
finally:
    for seat in (BOSS, OTHER):
        deciders.revoke(conn, seat)
    conn.close()
    call("DELETE", purge)
    left = call("GET", purge)[1]
    makers = call("GET", "/api/decision-makers")[1]
    check("cleanup: no question is left and no test seat has a role", left == [] and not {BOSS, OTHER} & set(makers), str(left)[:200])
    print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
