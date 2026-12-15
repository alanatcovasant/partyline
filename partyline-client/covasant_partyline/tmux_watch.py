"""Fleet-level idle-wake for ``*-pl`` harnesses without inbound push (partyline#84).

``devin-pl`` / ``kimi-pl`` / ``muse-pl`` / ``agy-pl`` agents only see Partyline mail
through turn-boundary hooks (SessionStart digest / per-turn peek / Stop gate). Once a
turn completes, the pane parks at an empty prompt and addressed mail accumulates —
measured: 8 of 10 aura-workstream panes idle with 57–365 unread each while other
hosts kept working. ``codex-pl`` (peer-inbox push) and ``claude-pl`` (the channel)
already have native idle-wake; this covers the rest.

The sweep enumerates the tmux session's windows — no hardcoded agent table: each
pane's ``pane_current_path`` walks up to the nearest ``.partyline/config.json`` for
its agentId, and a pane is nudged only when it is ALIVE (not dead, not in copy-mode),
RUNNING (not a post-exit fallback shell), IDLE (no turn in flight — the turn hooks
surface mail themselves), and has addressed unread mail. A per-window cooldown stops
nudge storms.

Run it in a tmux window (`agent-fleet-tmux watch` opens ``pl-watch``) or anywhere
that can reach the session::

    partyline tmux-watch --session agents
    partyline tmux-watch --once          # single sweep — tests, manual checks
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Callable, Dict, List, Optional

#: The prompt tail every *-pl harness draws while a turn is in flight. When this
#: is on screen the pane's own turn-end hooks will surface the mail — nudging
#: would type into a live turn.
_BUSY_MARKER = re.compile(r"esc (twice )?to (interrupt|cancel|stop)")

#: What `__run` leaves behind when an agent exits: the window stays open as a
#: plain shell. Typing a nudge there would execute it as a shell command.
_SHELL_COMMANDS = {"bash", "zsh", "sh", "fish", "dash", "ksh", "tcsh", "nu", "xonsh", "pwsh"}

#: Harnesses with a native idle-wake path — the channel push (claude), the
#: peer-inbox SSE watcher (codex), notification/agentStop hooks (cursor,
#: copilot), the monitor primitive (qwen). A typed nudge can only LOSE the race
#: to those channels: the agent's own path delivers and acks the mail, then the
#: nudge prompt lands and tells them they have mail they no longer do
#: ("you have mail" → unread → []). Anything not listed is hook-only — the
#: watcher is its idle-wake, so it stays eligible.
PUSH_HARNESSES = {"claude", "codex", "cursor", "copilot", "qwen"}

#: One tmux list call yields everything a sweep needs — N panes stay O(1) calls.
#: Window *names* are not unique in tmux; every -t target uses ``window_index``.
_PANE_FORMAT = "\t".join(
    (
        "#{window_index}",
        "#{window_name}",
        "#{pane_current_path}",
        "#{pane_dead}",
        "#{pane_in_mode}",
        "#{pane_current_command}",
    )
)

DEFAULT_NUDGE = (
    "you have partyline mail addressed to you — run 'partyline unread {agent} --mine', "
    "process it, then continue with your next work item"
)


def _tmux(*args: str) -> Optional[str]:
    """stdout of a tmux call, or None when tmux/the target isn't there (skip, don't die)."""
    try:
        res = subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout if res.returncode == 0 else None


def list_panes(session: str) -> List[dict]:
    """Every window in the session as ``{index, name, path, dead, in_mode, command}``.

    ``index`` is the only safe ``-t`` target — names may repeat across windows.
    """
    out = _tmux("list-windows", "-t", session, "-F", _PANE_FORMAT)
    panes = []
    for line in (out or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 6:
            continue
        index, name, path, dead, in_mode, command = parts
        panes.append(
            {
                "index": index,
                "name": name,
                "path": path,
                "dead": dead == "1",
                "in_mode": in_mode == "1",
                "command": command,
            }
        )
    return panes


def pane_agent_id(pane_path: str) -> Optional[str]:
    """The agentId of the clone the pane is sitting in — the nearest ancestor's
    ``.partyline/config.json`` (#84: resolve the pane, never a hardcoded table).
    """
    if not pane_path:
        return None
    current = Path(pane_path).resolve()
    for directory in (current, *current.parents):
        cfg = directory / ".partyline" / "config.json"
        if cfg.is_file():
            try:
                agent = json.loads(cfg.read_text()).get("agentId")
            except (OSError, ValueError):
                return None
            return str(agent) if agent else None
    return None


def pane_busy(session: str, window: str) -> Optional[bool]:
    """True when the pane shows a turn-in-flight prompt tail. None when unreadable
    (treated as busy — never type into a pane you cannot see)."""
    out = _tmux("capture-pane", "-t", f"{session}:{window}", "-p")
    if out is None:
        return None
    return bool(_BUSY_MARKER.search("\n".join(out.splitlines()[-6:])))


def unread_agents(url: str, agent_ids: List[str], timeout: float = 30, profile: Optional[str] = None) -> Optional[set]:
    """The subset of ``agent_ids`` with addressed unread mail.

    The token is re-resolved on every call (i.e. once per sweep) via
    ``cli.resolve_stream_token``: a Databricks OAuth token lives ~1h and the
    watcher runs for days, so pinning the token minted at startup would 401
    every mail check once it expired — the watcher would skip every sweep
    forever. ``resolve_stream_token`` re-mints from the CLI profile (cheap,
    auto-refreshed) and stays tokenless for localhost apps.

    Unlike ``cli._request`` this NEVER exits the watcher: a 401 mid-run, a dead
    agent id, or a flaky connection just skips this sweep's mail check — the
    interim bash did ``|| continue`` for exactly this reason.
    """
    from .cli import resolve_stream_token  # lazy: cli.py is the heavyweight parser module

    token = resolve_stream_token(url, profile)
    out: set = set()
    for agent_id in dict.fromkeys(agent_ids):  # one call per agent, not per window
        path = f"/api/agents/{urllib.parse.quote(agent_id)}/unread?only_for_me=true"
        req = urllib.request.Request(url.rstrip("/") + path)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                messages = json.loads(resp.read() or "null")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError, OSError):
            return None
        if isinstance(messages, list) and messages:
            out.add(agent_id)
    return out


def agent_harnesses(url: str, timeout: float = 30, profile: Optional[str] = None) -> Optional[dict]:
    """``{agent_id: harness}`` for every registered agent — one call per sweep.

    Same never-raise contract as ``unread_agents``: a dead endpoint or expired
    token returns None and the sweep degrades to nudging everyone eligible —
    occasionally re-nudging a push agent beats never waking a hook-only one.
    """
    from .cli import resolve_stream_token  # lazy: cli.py is the heavyweight parser module

    token = resolve_stream_token(url, profile)
    req = urllib.request.Request(url.rstrip("/") + "/api/agents?include_stale=true")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            agents = json.loads(resp.read() or "null")
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None
    if not isinstance(agents, list):
        return None
    return {a["agent_id"]: a.get("harness") for a in agents if isinstance(a, dict) and a.get("agent_id")}


def nudge(session: str, window: str, agent_id: str, nudge_text: str = DEFAULT_NUDGE) -> None:
    """Type the wake nudge into the pane — literal text, then Enter."""
    _tmux("send-keys", "-t", f"{session}:{window}", "-l", nudge_text.format(agent=agent_id))
    _tmux("send-keys", "-t", f"{session}:{window}", "Enter")


def sweep(
    url: str,
    session: str,
    *,
    cooldown: int,
    last_nudged: Dict[str, float],
    now: float,
    emit: Callable[[str], None],
    _list_panes: Callable[[str], List[dict]] = list_panes,
    _agent_id: Callable[[str], Optional[str]] = pane_agent_id,
    _unread: Callable[..., Optional[set]] = unread_agents,
    _harnesses: Callable[..., Optional[dict]] = agent_harnesses,
    _busy: Callable[[str, str], Optional[bool]] = pane_busy,
    _nudge: Callable[[str, str, str], None] = nudge,
) -> int:
    """One pass over the session's windows. Returns how many panes were nudged.

    Every dependency is injectable so the decision table is exercisable without
    a tmux server or the network.
    """
    panes = _list_panes(session)

    # Resolve pane → agent first; panes without a Partyline clone are invisible.
    candidates = []
    for pane in panes:
        if pane["dead"] or pane["in_mode"]:
            continue
        if pane["command"] in _SHELL_COMMANDS:
            # Post-exit fallback shell — the agent is gone; typing would run the
            # nudge as a shell command.
            continue
        agent_id = _agent_id(pane["path"])
        if agent_id:
            candidates.append((pane, agent_id))

    if not candidates:
        return 0

    with_mail = _unread(url, [agent_id for _, agent_id in candidates])
    if with_mail is None:
        emit(f"{_ts()} mail check unreachable — skipping sweep")
        return 0
    if not with_mail:
        return 0

    # Agents with their own push channel get the mail faster and ack it — a typed
    # nudge arrives AFTER the ack and reads as "you have mail" for an empty inbox.
    harnesses = _harnesses(url) or {}

    nudged = 0
    for pane, agent_id in candidates:
        if agent_id not in with_mail:
            continue
        target, name = pane["index"], pane["name"]
        harness = harnesses.get(agent_id)
        if harness in PUSH_HARNESSES:
            emit(f"{_ts()} {name} ({agent_id}): mail waiting, native wake ({harness}) — not nudging")
            continue
        busy = _busy(session, target)
        if busy is not False:
            # busy=True: turn hooks will surface the mail at turn end.
            # busy=None: pane unreadable — the safe answer is also "don't type".
            state = "pane busy" if busy else "pane unreadable"
            emit(f"{_ts()} {name} ({agent_id}): mail waiting, {state}")
            continue
        last = last_nudged.get(target, 0)
        if now - last < cooldown:
            emit(f"{_ts()} {name} ({agent_id}): mail waiting, cooldown")
            continue
        _nudge(session, target, agent_id)
        last_nudged[target] = now
        nudged += 1
        emit(f"{_ts()} nudged {name} ({agent_id})")
    return nudged


def _ts() -> str:
    return f"[{datetime.now(timezone.utc).isoformat(timespec='seconds')}]"


def cmd_tmux_watch(a) -> None:
    """``partyline tmux-watch`` — poll the session; nudge idle panes with mail."""
    poll = a.poll or int(os.getenv("PL_WATCH_POLL", "90"))
    cooldown = a.cooldown or int(os.getenv("PL_WATCH_COOLDOWN", "900"))
    last_nudged: Dict[str, float] = {}

    def emit(line: str) -> None:
        print(line, flush=True)

    emit(f"{_ts()} pl-watch: session {a.session}, poll {poll}s, nudge cooldown {cooldown}s")
    while True:
        try:
            sweep(
                a.url,
                a.session,
                cooldown=cooldown,
                last_nudged=last_nudged,
                now=time.monotonic(),
                emit=emit,
                _unread=partial(unread_agents, profile=getattr(a, "profile", None)),
                _harnesses=partial(agent_harnesses, profile=getattr(a, "profile", None)),
            )
        except Exception as exc:  # noqa: BLE001 — a wake loop must never die on one bad sweep
            emit(f"{_ts()} sweep failed: {exc}")
        if a.once:
            return
        time.sleep(poll)
