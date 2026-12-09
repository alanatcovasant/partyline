#!/usr/bin/env python3
"""Validator for #50 — cmdc-pl peer-inbox notification path.

Positive: push_inbox() drops a schema-valid follow-up message into a peer's
inbox (the contract command-code 1.95 consumes).
Negative: find_peer() refuses unknown pid/cwd; push to a missing endpoint dir
fails cleanly; a second run never double-delivers (unique msgIds).

Live check (optional, off by default): --live-endpoint <endpointId> pushes a
real message into a running session's inbox — use to eyeball delivery in a TUI.

Requirements: repo venv python; no server access needed (pure local contract).
"""
import json
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "partyline-client"))

os.environ["COMMANDCODE_HOME"] = tempfile.mkdtemp(prefix="cmdc-home-")

from covasant_partyline import cmdc_runner  # noqa: E402

cmdc_runner.CMDC_HOME = Path(os.environ["COMMANDCODE_HOME"])

FAILURES = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{' — ' + detail if detail and not cond else ''}")
    if not cond:
        FAILURES.append(name)


PEER = {
    "schema": 1,
    "endpointId": "11111111-2222-3333-4444-555555555555",
    "nonce": "x", "pid": 424242, "startedAt": 1,
    "sessionId": "sess-abc", "name": "validator",
    "host": "tui", "version": "1.95.0",
    "cwd": "/tmp/v", "state": "idle",
    "inbound": "auto", "messageable": True, "closing": False,
}

peers_dir = cmdc_runner.CMDC_HOME / "peers"
peers_dir.mkdir(parents=True)
(peers_dir / f"{PEER['endpointId']}.json").write_text(json.dumps(PEER))

# 1. find_peer resolves by pid+cwd (positive)
got = cmdc_runner.find_peer(424242, "/tmp/v", 0)
check("find_peer resolves session by pid+cwd", got and got["endpointId"] == PEER["endpointId"])

# 2. find_peer refuses strangers (negative)
# since_ms beyond the peer's startedAt defeats the cwd fallback too — a stale
# pid with no fresh same-cwd session yields nothing.
check("find_peer returns None for wrong pid", cmdc_runner.find_peer(999, "/tmp/v", 10**15) is None)
check("find_peer returns None for wrong cwd", cmdc_runner.find_peer(424242, "/elsewhere", 10**15) is None)

# 3. push_inbox writes a schema-valid message atomically (positive)
ok = cmdc_runner.push_inbox(PEER, "hello from validator")
check("push_inbox writes to new/", ok)
new = list((cmdc_runner.CMDC_HOME / "inbox" / PEER["endpointId"] / "new").glob("*.json"))
check("one message landed in new/", len(new) == 1, f"{len(new)}")
if new:
    m = json.loads(new[0].read_text())
    check("msgId matches /^m_[0-9a-z]{8,12}[0-9a-f]{8}$/",
          bool(re.match(r"^m_[0-9a-z]{8,12}[0-9a-f]{8}$", m.get("msgId", ""))))
    check("schema=1, delivery=follow-up (non-interrupting)",
          m.get("schema") == 1 and m.get("delivery") == "follow-up")
    check("to addresses the peer endpoint+session",
          m.get("to", {}).get("endpointId") == PEER["endpointId"]
          and m.get("to", {}).get("sessionId") == "sess-abc")
    check("expectReply false, tmp dir cleaned", m.get("expectReply") is False
          and not list((cmdc_runner.CMDC_HOME / "inbox" / PEER["endpointId"] / "tmp").glob("*")))

# 4. second push gets a fresh msgId — no overwrite/double-delivery (negative)
ok2 = cmdc_runner.push_inbox(PEER, "second")
new2 = list((cmdc_runner.CMDC_HOME / "inbox" / PEER["endpointId"] / "new").glob("*.json"))
check("repeat push yields distinct msgIds (no overwrite)", ok2 and len(new2) == 2)

# 5. push to a peer record missing endpointId fails cleanly (negative)
check("push without endpointId returns False",
      cmdc_runner.push_inbox({"endpointId": "", "sessionId": "s", "cwd": "/x"}, "x") is False)

# 6. interactive-vs-headless gate
check("-p headless skips watcher", cmdc_runner._wants_sse(["-p", "hi"]) is False)
check("subcommand skips watcher", cmdc_runner._wants_sse(["config", "list"]) is False)
check("bare TUI arms watcher", cmdc_runner._wants_sse([]) is True)

# 7. optional live push
if "--live-endpoint" in sys.argv:
    ep = sys.argv[sys.argv.index("--live-endpoint") + 1]
    live_home = Path.home() / ".commandcode"
    peer = {"endpointId": ep, "sessionId": "live-check", "cwd": os.getcwd()}
    cmdc_runner.CMDC_HOME = live_home
    ok = cmdc_runner.push_inbox(peer, "[validator] live inbox push check — ignore/ack freely")
    check("live endpoint push", ok)

print(f"\n{'ALL PASS' if not FAILURES else 'FAILURES: ' + ', '.join(FAILURES)}")
sys.exit(1 if FAILURES else 0)
