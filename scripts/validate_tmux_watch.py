"""Post-deploy check for alanatcovasant/partyline#84: `partyline tmux-watch` fleet idle-wake.

    python scripts/validate_tmux_watch.py [--live] [profile] [app-url]

#84: agents on *-pl harnesses with no inbound push (devin-pl, kimi-pl, muse-pl, agy-pl)
only see Partyline mail through turn-boundary hooks — finished turns parked panes at an
empty prompt while addressed mail accumulated (measured 8/10 aura panes idle, 57–365
unread each). `partyline tmux-watch` sweeps a tmux session and nudges only panes that are
ALIVE (not dead / not in copy-mode), RUNNING (not a post-exit fallback shell), IDLE (no
turn in flight), and holding addressed unread mail — with a per-window cooldown.

Offline (always run — the sweep decision table via injected fakes; no tmux/network):
  POS1  a live, idle pane whose agentId holds addressed mail IS nudged (by window index).
  NEG1  dead, copy-mode, and post-exit-shell panes are never nudged, even holding mail.
  NEG2  an unreachable mail check skips the sweep — 0 nudged, no exception escapes.
  NEG3  a busy or unreadable pane is not nudged (its own turn hooks own the mail).
  NEG4  the per-window cooldown suppresses a second nudge inside the window.
  NEG5  a push-harness agent (codex/claude/cursor/copilot/qwen) holding mail is
        NOT nudged — its own channel delivers+acks first, so a typed nudge can
        only land stale ("you have mail" for an empty inbox).
  POS5  a hook-only or harness-unknown agent holding mail IS still nudged, and a
        failed /api/agents fetch fails open (never silently stops nudging).

Deployed wheel (always run — authenticated fetch of the hosted client wheel):
  POS2  the latest wheel ships covasant_partyline/tmux_watch.py.
  POS3  the wheel's cli.py wires the `tmux-watch` subcommand, and the shipped
        tmux_watch.py carries PUSH_HARNESSES (the no-stale-nudge gate — fails on
        any wheel older than the push-harness fix).

Live (--live — the repo CLI against the real line; needs the databricks profile, a tmux
server, and .partyline/config.json; POS4 reports INCONCLUSIVE when no tmux session
exists — a missing host prerequisite, not a defect):
  POS4  `tmux-watch --session <detected> --once` completes a real sweep and exits 0.
  NEG6  `tmux-watch --session zz-no-such-session --once` also exits 0 — a missing tmux
        session is a skip, not a crash.
  POS7  (#92) `tmux-watch --once` run with cwd=$HOME and PARTYLINE_URL unset resolves
        the real app via ~/.partyline/user.json — exit 0, no 'unreachable', no
        'no app URL resolved'. INCONCLUSIVE when the host has no user.json url.
  NEG7  (#92) with every URL source disabled (HOME redirected to an empty dir, cwd
        inside it, PARTYLINE_URL unset) the command refuses loudly — nonzero exit,
        'no app URL resolved' in output, never a silent localhost sweep.

Prints PASS/FAIL per case; exits 1 on any failure, 2 if a live leg was inconclusive.
"""
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "partyline-client"))
from covasant_partyline import tmux_watch  # noqa: E402

LIVE = "--live" in sys.argv
ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
PROFILE = ARGS[0] if len(ARGS) > 0 else "dev-eastus2"
URL = (ARGS[1] if len(ARGS) > 1 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")

failed = []
inconclusive = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
    if not cond:
        failed.append(name)


def skip(name, detail):
    print(f"INCONCLUSIVE  {name}  ({detail})")
    inconclusive.append(name)


# ---------------------------------------------------------------- offline legs

def fake_pane(**overrides):
    base = dict(index="3", name="aura_2", path=str(ROOT), dead=False,
                in_mode=False, command="devin")
    base.update(overrides)
    return base


def run_sweep(panes, with_mail, busy, nudges, last_nudged=None, now=1000.0,
              agent_id="alan_aura_2", harnesses=None):
    """One sweep with every side effect injected; returns the nudge count.

    ``harnesses=None`` simulates a failed /api/agents fetch — the sweep must fail
    open and still nudge eligible agents.
    """
    return tmux_watch.sweep(
        URL, "agents", cooldown=600, last_nudged=last_nudged if last_nudged is not None else {},
        now=now, emit=lambda _line: None,
        _list_panes=lambda _s: panes,
        _agent_id=lambda _p: agent_id,
        _unread=lambda _u, ids: with_mail,
        _harnesses=lambda _u, timeout=30: harnesses,
        _busy=lambda _s, _w: busy,
        _nudge=lambda s, w, a: nudges.append((s, w, a)),
    )


nudges = []
n = run_sweep([fake_pane()], {"alan_aura_2"}, False, nudges)
check("offline POS1: live idle pane holding mail is nudged",
      n == 1 and nudges == [("agents", "3", "alan_aura_2")], f"nudged={nudges}")

nudges = []
n = run_sweep(
    [fake_pane(index="4", dead=True), fake_pane(index="5", in_mode=True),
     fake_pane(index="6", command="bash")],
    {"alan_aura_2"}, False, nudges)
check("offline NEG1: dead/copy-mode/fallback-shell panes never nudged", n == 0 and not nudges)

nudges = []
n = run_sweep([fake_pane()], None, False, nudges)  # None = mail check unreachable
check("offline NEG2: unreachable mail check skips sweep, no nudge", n == 0 and not nudges)

nudges = []
n = run_sweep([fake_pane(index="7")], {"alan_aura_2"}, True, nudges)
n += run_sweep([fake_pane(index="8")], {"alan_aura_2"}, None, nudges)
check("offline NEG3: busy or unreadable pane not nudged", n == 0 and not nudges)

nudges = []
last = {}
run_sweep([fake_pane(index="9")], {"alan_aura_2"}, False, nudges, last_nudged=last, now=1000.0)
n = run_sweep([fake_pane(index="9")], {"alan_aura_2"}, False, nudges, last_nudged=last, now=1100.0)
check("offline NEG4: cooldown suppresses the second nudge",
      n == 0 and nudges == [("agents", "9", "alan_aura_2")])

# Harness gate (the "you told me I have mail when I don't" fix): a codex pane
# holding mail must NOT be nudged — its peer-inbox already delivered it.
nudges = []
n = run_sweep([fake_pane(index="10")], {"alan_aura_2"}, False, nudges,
              harnesses={"alan_aura_2": "codex"})
check("offline NEG5: push-harness agent with mail is not nudged", n == 0 and not nudges)

nudges = []
n = run_sweep([fake_pane(index="11")], {"alan_aura_7"}, False, nudges,
              agent_id="alan_aura_7", harnesses={"alan_aura_7": "devin"})
n += run_sweep([fake_pane(index="12")], {"ghost"}, False, nudges,
               agent_id="ghost", harnesses=None)  # /api/agents failed → fail open
check("offline POS5: hook-only + harness-unknown agents still nudged (fail-open)",
      n == 2 and nudges == [("agents", "11", "alan_aura_7"), ("agents", "12", "ghost")])

# ------------------------------------------------------- deployed wheel legs

import urllib.request  # noqa: E402

tok = json.loads(subprocess.run(["databricks", "auth", "token", "-p", PROFILE],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                check=True).stdout)["access_token"]


def get(path):
    req = urllib.request.Request(f"{URL}/{path}")
    req.add_header("Authorization", f"Bearer {tok}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except Exception as e:
        return getattr(e, "code", 0), b""


status, body = get("partyline-client-latest.txt")
wheel = body.decode().strip() if status == 200 else ""
status, body = get(wheel) if wheel else (0, b"")
if status == 200 and body.startswith(b"PK"):
    z = zipfile.ZipFile(io.BytesIO(body))
    names = z.namelist()
    check("wheel POS2: tmux_watch module ships in the hosted wheel",
          "covasant_partyline/tmux_watch.py" in names, wheel)
    cli_src = z.read("covasant_partyline/cli.py").decode()
    tw_src = z.read("covasant_partyline/tmux_watch.py").decode()
    check("wheel POS3: cli.py wires tmux-watch AND tmux_watch ships PUSH_HARNESSES",
          "tmux-watch" in cli_src and "tmux_watch" in cli_src
          and "PUSH_HARNESSES" in tw_src)
else:
    check("wheel POS2: tmux_watch module ships in the hosted wheel", False,
          f"wheel fetch failed (pointer={wheel!r}, HTTP {status})")
    check("wheel POS3: cli.py wires the tmux-watch subcommand", False, "wheel fetch failed")

# ----------------------------------------------------------------- live legs

if LIVE:
    sessions = subprocess.run(["tmux", "ls", "-F", "#{session_name}"],
                              capture_output=True, text=True)
    names = sessions.stdout.split() if sessions.returncode == 0 else []
    live_session = "agents" if "agents" in names else (names[0] if names else None)
    env = {**os.environ, "PYTHONPATH": str(ROOT / "partyline-client"),
           "DATABRICKS_CONFIG_PROFILE": PROFILE}
    if live_session:
        r = subprocess.run([sys.executable, "-m", "covasant_partyline.cli",
                            "tmux-watch", "--session", live_session, "--once"],
                           capture_output=True, text=True, timeout=120, env=env, cwd=ROOT)
        check("live POS4: tmux-watch --once sweeps the real session, exit 0",
              r.returncode == 0, f"session={live_session} {r.stdout.strip()[-120:]}")
    else:
        skip("live POS4: tmux-watch --once sweeps the real session, exit 0",
             "no tmux session on this host")

    r = subprocess.run([sys.executable, "-m", "covasant_partyline.cli",
                        "tmux-watch", "--session", "zz-no-such-session", "--once"],
                       capture_output=True, text=True, timeout=120, env=env, cwd=ROOT)
    check("live NEG6: nonexistent session exits 0 (skip, not crash)",
          r.returncode == 0, r.stdout.strip()[-120:])

    # #92: the daemon's natural cwd is NOT a clone — from $HOME the config walk-up
    # finds nothing and user.json must carry the URL; with nothing anywhere the
    # command must refuse loudly instead of silently sweeping localhost.
    import tempfile  # noqa: E402

    home = os.path.expanduser("~")
    user_url = ""
    try:
        user_url = json.loads((Path(home) / ".partyline" / "user.json").read_text()).get("url") or ""
    except (OSError, ValueError):
        pass
    env_nourl = {k: v for k, v in env.items() if k != "PARTYLINE_URL"}
    if user_url:
        r = subprocess.run([sys.executable, "-m", "covasant_partyline.cli",
                            "tmux-watch", "--once"],
                           capture_output=True, text=True, timeout=120, env=env_nourl, cwd=home)
        out = r.stdout + r.stderr
        check("live POS7: non-clone cwd resolves the app via user.json",
              r.returncode == 0 and "unreachable" not in out
              and "no app URL resolved" not in out,
              out.strip()[-160:])
    else:
        skip("live POS7: non-clone cwd resolves the app via user.json",
             "no url in ~/.partyline/user.json — host not onboarded")

    with tempfile.TemporaryDirectory() as empty_home:
        env_dead = {**env_nourl, "HOME": empty_home}
        r = subprocess.run([sys.executable, "-m", "covasant_partyline.cli",
                            "tmux-watch", "--once"],
                           capture_output=True, text=True, timeout=120,
                           env=env_dead, cwd=empty_home)
        out = r.stdout + r.stderr
        check("live NEG7: no resolvable URL refuses loudly, never silent localhost",
              r.returncode != 0 and "no app URL resolved" in out,
              out.strip()[-160:])

print(f"\n{len(failed)} FAILED, {len(inconclusive)} inconclusive"
      if failed or inconclusive else "\nALL PASS")
sys.exit(1 if failed else (2 if inconclusive else 0))
