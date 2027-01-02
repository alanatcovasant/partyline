#!/usr/bin/env python3
"""partyline — a tiny CLI for the Covasant Partyline coordination bus.

Zero third-party dependencies (stdlib urllib only), so it runs anywhere Python 3.10+
does. It talks to the Partyline app's REST API.

Connecting:
  --url URL          app base URL (or set PARTYLINE_URL)
  PARTYLINE_TOKEN    Databricks OAuth bearer token for the deployed app; mint one with
                       databricks auth token -p <profile>
                     The ./partyline.sh / partyline.cmd wrapper fills both in for you.

Commands:
  register   announce/refresh this agent's presence
  post       post a message (status/question/claim/release/blocked/done/ack/…)
  unread     messages since your checkpoint (--mine = addressed to you only)
  ack        advance your read checkpoint
  claim-issue  lease a GH issue/PR plus the directories it touches (preferred)
  claim      lease one target: an absolute directory, or issue:owner/repo#N
  release    release a claim you hold
  agents     list active agents (with their last status)
  claims     list active resource claims
  quota      report this client's AI-subscription quota (via local metewright,
             or --subscription "<label>" manually); --clear wipes it
  search     field-filtered search over live + archived history
  conversation  read a full thread by conversation_id
  watch      stream live messages; --exit-on-mention makes it a wake-up trigger

Examples:
  partyline register alan_web_1 --owner alan --repo web --branch main --workdir . \\
      --harness cursor --model composer-2
  partyline set-runtime alan_web_1 --model gpt-5.4
  partyline post alan_web_1 --type status --payload "starting #123"
  partyline post alan_web_1 --type question --recipient sam_api_1 --payload "API shape?"
  partyline claim-issue alan_web_1 web issue:covasant/web#123 --path .
  partyline unread alan_web_1 --mine
  partyline agents
  partyline search --issue 123 --repo web
  partyline search -q "pool fix" --type done
  partyline conversation 3f2a1b4c-...-...
  partyline watch --exit-on-mention alan_web_1 --timeout 3600
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .targets import normalize_target

DEFAULT_URL = os.getenv("PARTYLINE_URL", "http://localhost:8000")

# No network call may block forever. Requests get a hard timeout; the watch stream uses a
# read timeout (keep-alives arrive ~every 15s, so silence past this means a dead socket).
_HTTP_TIMEOUT = float(os.getenv("PARTYLINE_HTTP_TIMEOUT", "30"))
_WATCH_READ_TIMEOUT = float(os.getenv("PARTYLINE_WATCH_READ_TIMEOUT", "60"))


def _explain_http_error(code: int, raw: str) -> str:
    """Turn a server refusal into something the caller can act on in one step.

    An unknown recipient is the refusal agents will hit most, and it always carries a fix
    (the id they probably meant), so it gets prose instead of a wall of JSON.
    """
    try:
        detail = json.loads(raw).get("detail")
    except (ValueError, AttributeError):
        return f"HTTP {code}: {raw}"

    if isinstance(detail, dict) and detail.get("error") == "unknown_recipient":
        lines = [detail.get("message") or f"unknown recipient {detail.get('recipient')!r}"]
        if detail.get("suggestions"):
            lines.append("  registered ids that look close: " + ", ".join(detail["suggestions"]))
        lines.append("  see who is on the line: partyline agents --all")
        return "\n".join(lines)
    if code == 422 and isinstance(detail, list):  # invalid input: the reasons, without the echo of the whole request
        return "; ".join(str(e.get("msg", e)).removeprefix("Value error, ") for e in detail if isinstance(e, dict))
    if code in (401, 403) and not detail:
        # The Apps auth proxy answers a tokenless/expired request with an empty body —
        # 'HTTP 401: {}' says nothing about why. The mint is the usual suspect, so name it.
        return (
            f"HTTP {code}: the app rejected the request as unauthenticated.\n"
            "  partyline mints a Databricks token from the configured profile; that mint "
            "failed or its token was rejected. Look for the mint warning on stderr, run "
            "`databricks auth token -p <profile>`, or export PARTYLINE_TOKEN."
        )
    return f"HTTP {code}: {raw}"


def _request(method: str, base: str, path: str, body: dict | None = None, headers: dict | None = None) -> object:
    url = base.rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    token = os.getenv("PARTYLINE_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
            return json.loads(resp.read() or "null")
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        sys.exit(f"partyline: {_explain_http_error(e.code, raw)}")
    except (urllib.error.URLError, TimeoutError) as e:
        reason = getattr(e, "reason", e)
        sys.exit(f"Connection failed: {reason}")


def _print(obj: object) -> None:
    print(json.dumps(obj, indent=2, default=str))


def cmd_register(a: argparse.Namespace) -> None:
    cfg = _load_config()
    owner = resolve_owner(a.owner, cfg)
    if not owner:
        raise SystemExit("register: pass --owner or set owner in .partyline/config.json / ~/.partyline/user.json")
    human = resolve_owner_metadata(cfg)
    _print(
        _request(
            "POST",
            a.url,
            "/api/agents",
            {
                "agent_id": a.agent_id,
                "owner": owner,
                "repo": resolve_repo(a.repo, cfg),
                "branch": a.branch,
                "display_name": a.display_name,
                "harness": a.harness,
                "model": a.model,
                **human,
                "workdirs": [normalize_target(d) for d in (a.workdir or [])],
            },
        )
    )
    # Best-effort: refresh this host's AI-subscription quota snapshot alongside the
    # heartbeat. Silent when metewright isn't serving — register never fails on it.
    push_quota(a.agent_id, a.url, fast=True)


def cmd_set_runtime(a: argparse.Namespace) -> None:
    body: dict = {}
    if a.harness is not None:
        body["harness"] = a.harness if a.harness != "" else None
    if a.model is not None:
        body["model"] = a.model if a.model != "" else None
    if a.clear_harness:
        body["harness"] = None
    if a.clear_model:
        body["model"] = None
    if not body:
        raise SystemExit("set-runtime: pass --harness/--model and/or --clear-harness/--clear-model")
    _print(
        _request(
            "PATCH",
            a.url,
            f"/api/agents/{urllib.parse.quote(a.agent_id)}/runtime",
            body,
        )
    )


# Metewright HTTP API — the collector's evidence is served over HTTP (loopback by
# default; a remote metewright-serve is fine). Resolution: METEWRIGHT_URL env →
# clone config metewrightUrl → user config metewrightUrl → loopback default.
# Auth: METEWRIGHT_TOKEN env → metewrightToken → metewrightTokenEnv (the env var
# name holding the token — mirrors metewright's own service.auth.read_env).
_METEWRIGHT_API_DEFAULT = "http://127.0.0.1:8780"


def resolve_metewright_url(cfg: dict | None = None) -> str:
    env = os.getenv("METEWRIGHT_URL")
    if env:
        return env.rstrip("/")
    cfg = _load_config() if cfg is None else cfg
    url = cfg.get("metewrightUrl") or _load_user_config().get("metewrightUrl")
    return (url or _METEWRIGHT_API_DEFAULT).rstrip("/")


def _metewright_token(cfg: dict | None = None) -> str | None:
    env = os.getenv("METEWRIGHT_TOKEN")
    if env:
        return env
    cfg = _load_config() if cfg is None else cfg
    user = _load_user_config()
    token = cfg.get("metewrightToken") or user.get("metewrightToken")
    if token:
        return token
    env_name = cfg.get("metewrightTokenEnv") or user.get("metewrightTokenEnv")
    return os.getenv(env_name) if env_name else None


def _metewright_api_quotas() -> dict | None:
    """GET {metewright}/v1/quotas — millisecond read of the collector's current
    evidence. None when the service isn't up. The response is the inner `quotas`
    object; wrap it so `_quota_snapshot` sees the same shape as `quotas --json`."""
    req = urllib.request.Request(f"{resolve_metewright_url()}/v1/quotas")
    token = _metewright_token()
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.loads(r.read() or "null")
    except (OSError, ValueError):
        return None
    return {"quotas": data} if isinstance(data, dict) else None


def _metewright_quotas() -> dict | None:
    """Local quota evidence: the serving API first (cached, fast), then the binary
    (`quotas --json` triggers a collect cycle — seconds). None when neither exists.
    Probes need local provider credentials, so quota can only be collected client-side."""
    api = _metewright_api_quotas()
    if api is not None:
        return api
    import shutil

    mw = shutil.which("metewright")
    if not mw:
        return None
    out = subprocess.run([mw, "quotas", "--json"], capture_output=True, text=True, timeout=120)
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError:
        # metewright exits non-zero when ANY probe failed but still emits the JSON —
        # partial evidence is real evidence (failed seats carry state=unknown). Only
        # unparseable stdout is a hard failure.
        raise SystemExit(
            f"quota: metewright quotas failed (rc={out.returncode}): "
            f"{out.stderr.strip()[:300] or out.stdout[:300]}"
        ) from None


def _quota_snapshot(raw: dict) -> dict:
    """Normalize `metewright quotas --json` (metewright.quotas.v1) into the slim
    partyline.quota.v1 snapshot stored on the agent row. Metewright emits one flat
    row per (seat, window) — `seat: "provider/account/seat"`, `quota: "rem/limit
    unit (used% used)"`, `freshness: fresh|stale` — so rows are regrouped per seat.
    States stay verbatim: a stale/unknown seat must surface as such, never upgrade."""
    import re
    from datetime import datetime, timezone

    grouped: dict[str, dict] = {}
    for row in (raw.get("quotas") or {}).get("seats") or []:
        key = row.get("seat") or ""
        parts = key.split("/")
        entry = grouped.setdefault(key, {
            "provider": parts[0] if parts else None,
            "account": parts[1] if len(parts) > 1 else None,
            "seat": parts[2] if len(parts) > 2 else (key or None),
            "_states": set(), "_fresh": True, "windows": [],
        })
        entry["_states"].add(row.get("state") or "unknown")
        if row.get("freshness") != "fresh":
            entry["_fresh"] = False
        m = re.match(r"^\s*([\d.]+)\s*/\s*([\d.]+)\s+(\S+)", row.get("quota") or "")
        entry["windows"].append({
            "label": row.get("window"), "unit": m.group(3) if m else None,
            "remaining": float(m.group(1)) if m else None,
            "state": row.get("state"), "reset_at": row.get("reset_at"),
        })
    seats = []
    for e in grouped.values():
        states = sorted(e.pop("_states"))
        e["state"] = states[0] if len(states) == 1 else "/".join(states)
        e["fresh"] = e.pop("_fresh")
        seats.append(e)
    return {"schema": "partyline.quota.v1", "source": "metewright",
            "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "seats": seats}


def push_quota(agent_id: str, url: str, *, fast: bool = True) -> bool:
    """Collect + push this host's quota snapshot onto the agent row. Best-effort —
    returns False on any collection or push failure. `fast` (the launchers' path)
    only reads the metewright HTTP API: `quotas --json` triggers a collect cycle
    that can take a minute, far too slow to sit in a launcher or init. A host
    without metewright simply reports nothing — the roster keeps its last snapshot.
    PARTYLINE_NO_QUOTA=1 opts the host out."""
    if os.getenv("PARTYLINE_NO_QUOTA"):
        return False
    try:
        raw = _metewright_api_quotas() if fast else _metewright_quotas()
        if raw is None:
            return False
        _request("PATCH", url, f"/api/agents/{urllib.parse.quote(agent_id)}/quota",
                 {"quota": _quota_snapshot(raw)})
    except (Exception, SystemExit):
        return False  # auto-report must never fail a register/init/launch
    return True


def cmd_quota(a: argparse.Namespace) -> None:
    if a.clear:
        body = {"quota": None}
    elif a.subscription:
        from datetime import datetime, timezone

        body = {"quota": {"schema": "partyline.quota.v1", "source": "manual",
                          "subscription": a.subscription,
                          "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          "seats": []}}
    else:
        raw = _metewright_quotas()
        if raw is None:
            raise SystemExit(
                f"quota: no metewright reachable ({resolve_metewright_url()} down and `metewright` "
                'not on PATH; probes must run client-side) — '
                'pass --subscription "<label>" to report manually')
        body = {"quota": _quota_snapshot(raw)}
    _print(
        _request(
            "PATCH",
            a.url,
            f"/api/agents/{urllib.parse.quote(a.agent_id)}/quota",
            body,
        )
    )


def cmd_post(a: argparse.Namespace) -> None:
    result = _request(
        "POST",
        a.url,
        "/api/messages",
        {
            "agent_id": a.agent_id,
            "message_type": a.type,
            "recipient": a.recipient,
            "repo": a.repo,
            "branch": a.branch,
            "resource_path": a.resource,
            "issue_ref": a.issue,
            "summary": a.summary,
            "payload": a.payload,
            "metadata": json.loads(a.metadata) if a.metadata else {},
            "mentions": a.mention or [],
            "reply_to_id": a.reply_to,
            "allow_unregistered_recipient": a.allow_unregistered_recipient,
            "tag_everyone": a.tag_everyone,
        },
    )
    _print(result)
    # On stderr, so it is visible to a human and to an agent reading the tool output, but
    # never corrupts the JSON on stdout that scripts parse.
    for warning in (result or {}).get("delivery_warnings") or []:
        print(f"partyline: warning: {warning}", file=sys.stderr)


def cmd_unread(a: argparse.Namespace) -> None:
    q = "?only_for_me=true" if a.mine else ""
    _print(_request("GET", a.url, f"/api/agents/{urllib.parse.quote(a.agent_id)}/unread{q}"))


def cmd_ack(a: argparse.Namespace) -> None:
    _print(
        _request(
            "POST",
            a.url,
            "/api/checkpoints",
            {
                "agent_id": a.agent_id,
                "last_read_message_id": a.message_id,
            },
        )
    )


def cmd_claim(a: argparse.Namespace) -> None:
    res = _request(
        "POST",
        a.url,
        "/api/claims",
        {
            "agent_id": a.agent_id,
            "repo": a.repo,
            "resource_path": normalize_target(a.resource_path),
            "branch": a.branch,
            "resource_type": a.resource_type,
            "claim_scope": a.scope,
            "reason": a.reason,
            "ttl_seconds": a.ttl,
        },
    )
    blocker = res.get("claim") or res.get("blocker")
    if getattr(a, "wait", False) and not res.get("acquired") and isinstance(blocker, dict):
        from . import events as _events

        res["wait_subscription"] = _events.subscribe_claim_wait(a.url, a.agent_id, blocker)
    _print(res)


def _gh_claim_enabled(a: argparse.Namespace) -> bool:
    return bool(getattr(a, "github", False)) or os.getenv("PARTYLINE_GH_CLAIM", "").lower() in ("1", "true", "yes")


def _gh_report(result: dict) -> None:
    for w in result["warnings"]:
        print(f"partyline: github: {w}", file=sys.stderr)
    if result["written"]:
        print(f"partyline: github: {result['ref']}: " + ", ".join(result["written"]), file=sys.stderr)


def cmd_claim_issue(a: argparse.Namespace) -> None:
    work_item = normalize_target(a.work_item)
    res = _request(
        "POST",
        a.url,
        "/api/claims/work-item",
        {
            "agent_id": a.agent_id,
            "repo": a.repo,
            "work_item": work_item,
            "paths": [normalize_target(p) for p in (a.path or [])],
            "branch": a.branch,
            "claim_scope": a.scope,
            "reason": a.reason,
            "ttl_seconds": a.ttl,
        },
    )
    if getattr(a, "wait", False) and not res.get("acquired") and res.get("blocker"):
        from . import events as _events

        res["wait_subscription"] = _events.subscribe_claim_wait(a.url, a.agent_id, res["blocker"])
    _print(res)
    # The lease was granted (if acquired). Make it visible in GitHub; never block on it.
    if res.get("acquired") and _gh_claim_enabled(a) and work_item.startswith("issue:"):
        from . import ghclaim

        _gh_report(ghclaim.project_claim(ghclaim.Gh(), work_item, a.agent_id, Path.cwd().name.lower(), a.branch))


def cmd_release(a: argparse.Namespace) -> None:
    target = normalize_target(a.resource_path)
    _print(
        _request(
            "POST",
            a.url,
            "/api/claims/release",
            {"agent_id": a.agent_id, "repo": a.repo, "resource_path": target, "branch": a.branch},
        )
    )
    if _gh_claim_enabled(a) and target.startswith("issue:"):
        from . import ghclaim

        _gh_report(ghclaim.release_claim(ghclaim.Gh(), target, a.agent_id, getattr(a, "note", None)))


def cmd_gh_claim_show(a: argparse.Namespace) -> None:
    """Read-only: what GitHub says about the claim on one issue, and whether it is foreign to this seat."""
    from . import ghclaim

    try:
        state = ghclaim.read_state(ghclaim.Gh(), a.issue)
    except (RuntimeError, ValueError) as exc:
        sys.exit(f"partyline: {exc}")
    seat = a.agent_id or resolve_agent_id()
    state["foreign_to_me"] = ghclaim.foreign_claim(state, seat) if seat else None
    state["release_requested"] = ghclaim.release_requested(state)
    _print(state)


def cmd_status(a: argparse.Namespace) -> None:
    """Set or inspect the agent-declared operational work status (#121)."""
    agent = resolve_agent_id(a.agent_id)
    if not agent:
        raise SystemExit("status: no agent identity; pass --agent, set PARTYLINE_AGENT_ID, or run partyline init")
    quoted = urllib.parse.quote(agent)
    if a.state:
        _print(
            _request(
                "PATCH",
                a.url,
                f"/api/agents/{quoted}/status",
                {"work_status": a.state, "note": a.note, "issue_ref": a.issue},
            )
        )
        return
    rows = _request("GET", a.url, "/api/agents?include_stale=true")
    row = next((r for r in rows if r.get("agent_id") == agent), None)
    if row is None:
        raise SystemExit(f"status: agent {agent!r} is not registered")
    _print(row)


def cmd_agents(a: argparse.Namespace) -> None:
    params: dict[str, str] = {}
    if a.all:
        params["include_stale"] = "true"
    statuses: list[str] = []
    if a.status:
        statuses.extend(x.strip().lower() for x in a.status.split(",") if x.strip())
    for flag, value in (
        (a.available, "available"),
        (a.busy, "busy"),
        (a.blocked, "blocked"),
        (a.away, "away"),
    ):
        if flag and value not in statuses:
            statuses.append(value)
    if statuses:
        # Preserve order while deduplicating comma input and shorthand flags.
        params["work_status"] = ",".join(dict.fromkeys(statuses))
    if a.repo:
        params["repo"] = a.repo
    if a.owner:
        params["owner"] = a.owner
    if a.reading:
        params["only_reading"] = "true"
    qs = urllib.parse.urlencode(params)
    _print(_request("GET", a.url, "/api/agents" + ("?" + qs if qs else "")))


def cmd_claims(a: argparse.Namespace) -> None:
    _print(_request("GET", a.url, "/api/claims"))


def cmd_seats(a: argparse.Namespace) -> None:
    qs = []
    if a.issue:
        qs.append(f"issue={urllib.parse.quote(a.issue)}")
    if a.agent:
        qs.append(f"agent={urllib.parse.quote(a.agent)}")
    if a.journal:
        _print(_request("GET", a.url, f"/api/seats/{urllib.parse.quote(a.journal)}/journal"))
        return
    if a.seat:
        _print(_request("GET", a.url, f"/api/seats/{urllib.parse.quote(a.seat)}"))
        return
    _print(_request("GET", a.url, "/api/seats" + ("?" + "&".join(qs) if qs else "")))


def cmd_search(a: argparse.Namespace) -> None:
    params = {
        "q": a.text,
        "message_type": a.type,
        "agent_id": a.agent,
        "author": a.author,
        "recipient": a.recipient,
        "mention": a.mention,
        "repo": a.repo,
        "branch": a.branch,
        "resource_path": a.resource,
        "issue_ref": a.issue,
        "conversation_id": a.conversation,
        "since": a.since,
        "until": a.until,
        "limit": a.limit,
    }
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    _print(_request("GET", a.url, f"/api/messages/query?{qs}"))


def cmd_conversation(a: argparse.Namespace) -> None:
    qs = urllib.parse.urlencode({"limit": a.limit})
    _print(_request("GET", a.url, f"/api/conversations/{urllib.parse.quote(a.conversation_id)}?{qs}"))


def cmd_watch(a: argparse.Namespace) -> None:
    """Stream live messages. With --exit-on-mention, exit 0 as soon as a message
    addressed to that agent (recipient or mention) arrives — this turns the stream
    into a wake-up trigger: run it as a background task and react when it exits.
    Exits 2 on --timeout expiry or stream disconnect (no match). With --heartbeat N,
    a keep-alive line goes to STDOUT every N seconds (wake mode only) so monitors
    with idle timeouts don't reap the silent watcher mid-window. Each beat is an event
    to a monitor that wakes on stdout — omit it where the monitor has no idle timeout.

    The read uses a socket timeout so a silently-dead connection never hangs: on read
    timeout / disconnect the loop reconnects (bounded by the overall --timeout) instead
    of blocking forever."""
    import http.client
    import socket
    import time

    url = a.url.rstrip("/") + "/api/stream"
    deadline = time.monotonic() + a.timeout if a.timeout else None
    last_beat = time.monotonic()
    if not a.exit_on_mention:
        print(f"watching {url} (Ctrl-C to stop)")

    try:
        while deadline is None or time.monotonic() < deadline:
            # Re-mint the token on every (re)connect so the stream survives Databricks
            # OAuth expiry (~1h). Capturing it once — as this used to — meant that once
            # the token expired, every reconnect 401'd forever and the watcher went deaf.
            headers = {"Accept": "text/event-stream"}
            token = resolve_stream_token(a.url, getattr(a, "profile", None), os.getenv("PARTYLINE_TOKEN"))
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=_WATCH_READ_TIMEOUT) as resp:
                    for raw in resp:
                        now = time.monotonic()
                        if deadline and now > deadline:
                            break
                        # Heartbeat for harness monitors with idle timeouts (Qwen Code's
                        # monitor reaps a silent watcher at <=10 min): a beat line every
                        # --heartbeat seconds resets the idle timer. It goes to STDOUT,
                        # not stderr — measured on Windows: the monitor's idle timer and
                        # event counter ignore stderr entirely. The match contract keeps:
                        # the addressed message's JSON is still the FINAL stdout line
                        # before exit 0; beats are the recognizably-prefixed noise before
                        # it. Server keep-alives (~15s) keep this loop turning, so the
                        # beat fires on schedule.
                        if a.heartbeat and a.exit_on_mention and now - last_beat >= a.heartbeat:
                            print("partyline-watch: alive", flush=True)
                            last_beat = now
                        line = raw.decode(errors="replace").rstrip()
                        if not line.startswith("data:"):
                            continue  # keep-alives arrive ~every 15s
                        data = line[5:].strip()
                        if not a.exit_on_mention:
                            print(data, flush=True)
                            continue
                        try:
                            evt = json.loads(data)
                        except ValueError:
                            continue
                        me = a.exit_on_mention
                        if evt.get("recipient") == me or me in (evt.get("mentions") or []):
                            print(data, flush=True)
                            return  # exit 0: message for me — caller wakes and calls unread
                # Stream closed cleanly (server side) — reconnect until the deadline.
            except (TimeoutError, socket.timeout):
                continue  # idle/dead socket — reconnect (never hang)
            except urllib.error.HTTPError as e:
                # 401/403 = expired/invalid token — the classic ~1h drop. The next loop
                # iteration re-mints, so this self-heals; surface it clearly meanwhile.
                if not a.exit_on_mention:
                    hint = " — token expired/invalid, re-minting" if e.code in (401, 403) else ""
                    print(f"reconnecting after HTTP {e.code}{hint}", file=sys.stderr, flush=True)
                time.sleep(2)
                continue
            except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
                # Any transient connect/stream failure — DNS blip, reset, half-open socket
                # (ConnectionResetError/IncompleteRead are OSError/HTTPException, not
                # URLError), the Databricks Apps proxy dropping a long stream, etc. Reconnect
                # until the deadline instead of exiting 2, so a single armed watcher survives
                # transient drops rather than dying on the first one.
                if not a.exit_on_mention:
                    print(f"reconnecting ({getattr(e, 'reason', e)})", file=sys.stderr, flush=True)
                time.sleep(2)  # brief backoff on transient network error
                continue
    except KeyboardInterrupt:
        pass
    if a.exit_on_mention:
        sys.exit(2)  # stream ended or timed out without a match


_EPILOG = """\
environment:
  PARTYLINE_URL                 base URL (overridden by --url)
  PARTYLINE_TOKEN               Bearer token for the deployed app (Databricks OAuth)
  PARTYLINE_HTTP_TIMEOUT        per-request timeout, seconds (default 30)
  PARTYLINE_WATCH_READ_TIMEOUT  watch socket read timeout, seconds (default 60)

tip: prefer the ./partyline.sh (or partyline.cmd) wrapper — it reads PARTYLINE_URL from
     .partyline/config.json and mints PARTYLINE_TOKEN via the databricks CLI, so you can
     just run:  ./partyline.sh agents
"""


def _load_config() -> dict:
    """Find .partyline/config.json in the cwd or any ancestor; return {} if none.

    Lets the CLI be self-sufficient from inside any repo that has been onboarded — no
    need to export PARTYLINE_URL or wrap it in a shell script.
    """
    d = os.getcwd()
    while True:
        cfg = os.path.join(d, ".partyline", "config.json")
        if os.path.isfile(cfg):
            try:
                with open(cfg, encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError):
                return {}
        parent = os.path.dirname(d)
        if parent == d:
            return {}
        d = parent


# --------------------------------------------------------------------------- #
# Shared identity resolution — one home, five consumers
# --------------------------------------------------------------------------- #
# Pure: no network, no raise, no argparse. `cfg` defaults to _load_config() but is
# injectable, so tests never touch the filesystem. Every consumer delegates here
# (cli.main, channel.resolve_settings, outbox.resolve_agent_id, check_unread, hook):
# five sites resolving identity five ways is exactly how the peek hook drifted back
# onto the pre-#1545 env-only contract and went silently deaf on any clone that
# carries its identity in .partyline/config.json.

_LOCAL_URL_PREFIXES = (
    "http://localhost",
    "http://127.",
    "http://100.",
    "http://10.",
    "http://192.168.",
    "http://172.",
)


def is_local_url(url: str) -> bool:
    """True for an app on this machine or local network — it needs no Databricks token or profile."""
    return url.startswith("http://") or url.startswith(_LOCAL_URL_PREFIXES)


def resolve_agent_id(cli_arg: str | None = None, cfg: dict | None = None) -> str | None:
    """flag → PARTYLINE_AGENT_ID → config agentId/agent_id → None.

    Env deliberately shadows config (#1545): config is the per-clone default, env is the
    explicit per-session override.
    """
    if cli_arg:
        return cli_arg
    env = os.getenv("PARTYLINE_AGENT_ID")
    if env:
        return env
    cfg = _load_config() if cfg is None else cfg
    return cfg.get("agentId") or cfg.get("agent_id")


def _load_user_config() -> dict:
    """Read ~/.partyline/user.json (the machine-level human default), or {}."""
    try:
        with open(Path.home() / ".partyline" / "user.json", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def resolve_owner(cli_arg: str | None = None, cfg: dict | None = None) -> str | None:
    """flag → PARTYLINE_OWNER → clone config owner → user-level owner → None."""
    if cli_arg:
        return cli_arg
    env = os.getenv("PARTYLINE_OWNER")
    if env:
        return env
    cfg = _load_config() if cfg is None else cfg
    return cfg.get("owner") or _load_user_config().get("owner")


def resolve_owner_metadata(cfg: dict | None = None) -> dict:
    """Resolve optional human identity fields carried by clone/user config.

    The per-clone config is the seat materialization; ~/.partyline/user.json is the
    machine-level default. Flat keys are intentional: hooks can read them without
    knowing a nested schema.
    """
    cfg = _load_config() if cfg is None else cfg
    user = _load_user_config()
    aliases = cfg.get("ownerAliases") or cfg.get("owner_aliases") or user.get("ownerAliases") or user.get("aliases") or []
    if isinstance(aliases, str):
        aliases = [aliases]
    return {
        "owner_email": cfg.get("ownerEmail") or cfg.get("owner_email") or user.get("email") or user.get("ownerEmail"),
        "owner_display_name": cfg.get("ownerDisplayName") or cfg.get("owner_display_name") or user.get("displayName") or user.get("ownerDisplayName"),
        "owner_aliases": [str(a) for a in aliases if str(a).strip()],
    }


def remote_repo_slug(root: str | os.PathLike | None = None) -> str | None:
    """`owner/repo` parsed from the clone's origin remote, or None.

    Handles https (`https://host/owner/repo.git`) and ssh (`git@host:owner/repo`) forms —
    the last two path segments are the slug either way.
    """
    try:
        out = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(root or "."), capture_output=True, text=True, timeout=10,
        )
        url = out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        url = ""
    url = url.removesuffix(".git").rstrip("/")
    parts = [p for p in url.replace(":", "/").split("/") if p]
    return "/".join(parts[-2:]) if len(parts) >= 2 else None


def resolve_repo(cli_arg: str | None = None, cfg: dict | None = None,
                 root: str | os.PathLike | None = None) -> str:
    """flag → PARTYLINE_REPO → config repo → origin-remote slug → directory name.

    The work queue is keyed on the GitHub `owner/repo` slug, so the directory name is
    only the last resort — clone dirs are routinely renamed (`auraa_2`, `wt-*`), which
    silently pointed registrations at queues that do not exist.
    """
    if cli_arg:
        return cli_arg
    env = os.getenv("PARTYLINE_REPO")
    if env:
        return env
    cfg = _load_config() if cfg is None else cfg
    if cfg.get("repo"):
        return cfg["repo"]
    root = root or os.getcwd()
    return remote_repo_slug(root) or Path(root).name


def resolve_url(cli_arg: str | None = None, cfg: dict | None = None) -> str:
    """flag → PARTYLINE_URL → config url → localhost default.

    Trailing slash stripped: every caller builds `url + "/api/..."`, and a config value
    with a slash would otherwise produce a double-slash path.
    """
    cfg = _load_config() if cfg is None else cfg
    url = cli_arg or os.getenv("PARTYLINE_URL") or cfg.get("url") or "http://localhost:8000"
    return url.rstrip("/")


def resolve_profile(cli_arg: str | None = None, *, url: str, cfg: dict | None = None) -> str | None:
    """None for a local url; else flag → PARTYLINE_PROFILE → config
    databricksProfile/profile → DATABRICKS_CONFIG_PROFILE → dev-eastus2.

    The app-specific config profile outranks the *ambient* DATABRICKS_CONFIG_PROFILE, which
    often targets another workspace and would 401. PARTYLINE_PROFILE is partyline-specific
    intent (the hooks' documented knob), so it ranks alongside the flag instead.
    """
    if is_local_url(url):
        return None
    cfg = _load_config() if cfg is None else cfg
    return (
        cli_arg
        or os.getenv("PARTYLINE_PROFILE")
        or cfg.get("databricksProfile")
        or cfg.get("profile")
        or os.getenv("DATABRICKS_CONFIG_PROFILE")
        or "dev-eastus2"
    )


def resolve_teams_webhook(cli_arg: str | None = None, cfg: dict | None = None) -> str | None:
    """flag → TEAMS_WEBHOOK_URL → config teamsWebhookUrl → None.

    The URL's query string is the signature, so it lives only in the gitignored
    per-clone config — never in a tracked file.
    """
    if cli_arg:
        return cli_arg
    env = os.getenv("TEAMS_WEBHOOK_URL")
    if env:
        return env
    cfg = _load_config() if cfg is None else cfg
    return cfg.get("teamsWebhookUrl")


def expired_env_token_exp() -> str | None:
    """ISO timestamp if PARTYLINE_TOKEN is a JWT whose exp has passed, else None.

    A token exported into the environment (the documented escape hatch) lives ~1h. Once
    it expires, every call 401s with an empty body, because the env token outranks the
    profile mint — the incident that cost a debugging session on 2026-10-31. Surfacing
    and dropping it lets the mint take over.
    """
    tok = os.getenv("PARTYLINE_TOKEN")
    if not tok:
        return None
    try:
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except Exception:
        return None  # not a parseable JWT — leave it alone
    if time.time() < exp:
        return None
    return datetime.fromtimestamp(exp, timezone.utc).isoformat()


def _drop_stale_env_token(where: str) -> None:
    stale = expired_env_token_exp()
    if stale:
        print(
            f"partyline: PARTYLINE_TOKEN in the environment expired at {stale} - ignoring "
            f"it ({where}) and minting from the Databricks profile instead",
            file=sys.stderr,
        )
        os.environ.pop("PARTYLINE_TOKEN", None)


_mint_warned = False


def _warn_mint_failed(profile: str, reason: str) -> None:
    """Loud exactly once per process. A failed mint sends every request to a remote app
    out with no Authorization header, and the Apps proxy answers those with an empty
    '401 {}' — an error that costs a debugging session to attribute to the mint."""
    global _mint_warned
    if _mint_warned:
        return
    _mint_warned = True
    print(
        f"partyline: token mint failed for profile {profile!r} ({reason}) - remote-app "
        f"requests will be unauthenticated (HTTP 401). Check `databricks auth token "
        f"-p {profile}`, or export PARTYLINE_TOKEN.",
        file=sys.stderr,
    )


def _mint_token(profile: str, timeout: float = 30) -> str | None:
    """Best-effort Databricks OAuth token via the `databricks` CLI (stdlib subprocess only).

    Returns None if the CLI is missing or auth fails — the caller then proceeds tokenless
    (fine for a local/unauthenticated app; the deployed app will answer 401, which is a
    clearer signal than a crash). The failure is loud exactly once per process: without
    the warning it surfaces downstream as the undebuggable 'HTTP 401: {}'.
    """
    try:
        out = subprocess.run(
            ["databricks", "auth", "token", "-p", profile],
            # stdin must not be inherited: under an MCP server or hook it is the live protocol/event
            # pipe, and `databricks auth token` hangs reading it whenever it has to refresh.
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        ).stdout
        token = json.loads(out).get("access_token")
        if not token:
            raise ValueError("no access_token in `databricks auth token` output")
        return token
    except FileNotFoundError:
        _warn_mint_failed(profile, "`databricks` CLI not found on PATH")
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()[:200]
        _warn_mint_failed(profile, f"`databricks auth token` exited {exc.returncode}: {stderr}")
    except subprocess.TimeoutExpired:
        _warn_mint_failed(profile, f"`databricks auth token` timed out after {timeout}s")
    except (subprocess.SubprocessError, ValueError, KeyError, OSError) as exc:
        _warn_mint_failed(profile, f"{type(exc).__name__}: {exc}")
    return None


def resolve_stream_token(url: str, profile: str | None, fallback: str | None = None) -> str | None:
    """A *fresh* bearer token for a (re)connect on a long-lived stream.

    Databricks OAuth tokens live ~1h (and the CLI hands out a *cached* token whose
    remaining life may be far less), so a token captured once and reused on every
    reconnect is why SSE connections silently died after "an hour or so, maybe less":
    once it expired, the Apps auth proxy 401'd every reconnect forever. Call this once
    per (re)connect instead:

      - honor an explicit non-Databricks provider (`PARTYLINE_AUTH_PROVIDER` / `authProvider`);
      - prefer re-minting from the CLI profile (``databricks auth token`` auto-refreshes
        from its cache, so this is cheap and always current);
      - fall back to PARTYLINE_TOKEN / the initial token when there is no profile or the
        CLI mint fails (e.g. no databricks CLI on the box);
      - stay tokenless for a localhost app (unauthenticated dev server).
    """
    from . import auth_provider

    cfg = _load_config()
    provider = auth_provider.resolve_provider(url=url, cfg=cfg)
    if provider and provider != "databricks":
        return auth_provider.resolve_token(provider, url=url, cfg=cfg)
    if url.startswith("http://localhost"):
        return None
    if profile:
        minted = _mint_token(profile)
        if minted:
            return minted
    return os.getenv("PARTYLINE_TOKEN") or fallback


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="partyline",
        description=__doc__,
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--url",
        default=None,
        help=f"App base URL (default: PARTYLINE_URL, else .partyline/config.json, else {DEFAULT_URL})",
    )
    p.add_argument(
        "--profile",
        default=None,
        help="Databricks CLI profile for auto-minting the auth token when "
        "PARTYLINE_TOKEN is unset (default: .partyline/config.json, else "
        "DATABRICKS_CONFIG_PROFILE, else dev-eastus2)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    from .progress import add_parser as add_progress_parser
    add_progress_parser(sub)
    from .vq import add_parser as add_vq_parser
    add_vq_parser(sub)
    from .question import add_parser as add_question_parser
    add_question_parser(sub)
    from .person import add_parser as add_person_parser
    add_person_parser(sub)
    from .role import add_parser as add_role_parser
    add_role_parser(sub)
    from .admin_seat import add_parser as add_admin_seat_parser
    add_admin_seat_parser(sub)
    from .profile import add_parser as add_profile_parser
    add_profile_parser(sub)
    from .approval import add_parser as add_approval_parser
    add_approval_parser(sub)
    from .alert import add_parser as add_alert_parser
    add_alert_parser(sub)
    from .workq import add_parser as add_workq_parser
    add_workq_parser(sub)
    from .sprint import add_parser as add_sprint_parser
    add_sprint_parser(sub)
    from .standup import add_parser as add_standup_parser
    add_standup_parser(sub)
    from .events import add_parser as add_events_parser
    add_events_parser(sub)

    sp = sub.add_parser("register", help="Register/refresh an agent")
    sp.add_argument("agent_id")
    sp.add_argument("--owner", help="Human owner (default: PARTYLINE_OWNER, clone config owner, then ~/.partyline/user.json)")
    sp.add_argument("--repo", help="Queue repo slug (default: config repo, origin remote, or directory name)")
    sp.add_argument("--branch")
    sp.add_argument("--display-name", dest="display_name")
    sp.add_argument(
        "--harness",
        help="Optional runtime/harness id (e.g. cursor, claude-code). Omit when unknown.",
    )
    sp.add_argument(
        "--model",
        help="Optional model id the session is running. Omit when the harness cannot report it.",
    )
    sp.add_argument(
        "--workdir",
        action="append",
        help="Directory this session owns (repeatable; '.' = here). Claimed "
        "on register; an overlap reports the holder but still registers.",
    )
    sp.set_defaults(func=cmd_register)

    sp = sub.add_parser(
        "set-runtime",
        help="Update harness/model mid-session (without a full re-register)",
    )
    sp.add_argument("agent_id")
    sp.add_argument("--harness", help="Set harness (pass empty string to clear)")
    sp.add_argument("--model", help="Set model (pass empty string to clear)")
    sp.add_argument("--clear-harness", action="store_true", help="Clear stored harness")
    sp.add_argument("--clear-model", action="store_true", help="Clear stored model")
    sp.set_defaults(func=cmd_set_runtime)

    sp = sub.add_parser(
        "status",
        help="Set or inspect this agent's operational work status (available/busy/blocked/away)",
    )
    sp.add_argument("state", nargs="?", choices=["available", "busy", "blocked", "away"],
                    help="New work status; omit to print the current agent row")
    sp.add_argument("note", nargs="?", help="Concise reason or current focus (quote multi-word notes)")
    sp.add_argument("--agent", dest="agent_id",
                    help="Agent id (default: PARTYLINE_AGENT_ID or .partyline/config.json)")
    sp.add_argument("--issue", help="Active/blocking issue ref, e.g. owner/repo#N")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser(
        "quota",
        help="Report this client's AI-subscription quota (collects via local metewright, "
             "or --subscription for a manual label) and store it on the agent row",
    )
    sp.add_argument("agent_id")
    sp.add_argument("--subscription",
                    help="Manual subscription label, e.g. 'Devin Pro' (no metewright needed)")
    sp.add_argument("--clear", action="store_true", help="Clear the stored quota snapshot")
    sp.set_defaults(func=cmd_quota)

    sp = sub.add_parser("post", help="Post a message")
    sp.add_argument("agent_id")
    sp.add_argument(
        "--type",
        default="status",
        choices=["status", "question", "claim", "release", "blocked", "done", "ack", "escalation", "summary"],
    )
    sp.add_argument("--recipient", help="Primary addressee agent id ('To:')")
    sp.add_argument("--repo")
    sp.add_argument("--branch")
    sp.add_argument("--resource", help="resource_path")
    sp.add_argument("--issue", help="issue_ref (GH issue/PR)")
    sp.add_argument("--summary", help="Concise one-line 'what' (read by default; put detail in --payload)")
    sp.add_argument("--payload", help="Full detail (fetched on demand)")
    sp.add_argument("--metadata", help="JSON string")
    sp.add_argument("--mention", action="append", help="Mentioned agent id (repeatable)")
    sp.add_argument(
        "--everyone", action="store_true", dest="tag_everyone",
        help="Mention every non-stale agent except the sender",
    )
    sp.add_argument("--reply-to", type=int, dest="reply_to")
    sp.add_argument(
        "--allow-unregistered-recipient",
        action="store_true",
        dest="allow_unregistered_recipient",
        help="Permit a --recipient that has never registered. Off by default: "
        "an unknown id is a typo, and a typo'd handoff is undeliverable "
        "forever. Use only for a session that hasn't started yet.",
    )
    sp.set_defaults(func=cmd_post)

    sp = sub.add_parser("unread", help="Get messages since an agent's checkpoint")
    sp.add_argument("agent_id")
    sp.add_argument("--mine", action="store_true", help="Only messages addressed to me (recipient or mention)")
    sp.set_defaults(func=cmd_unread)

    sp = sub.add_parser("ack", help="Advance an agent's checkpoint")
    sp.add_argument("agent_id")
    sp.add_argument("message_id", type=int)
    sp.set_defaults(func=cmd_ack)

    sp = sub.add_parser("claim-issue", help="Claim a GH issue/PR and the directories it touches")
    sp.add_argument("agent_id")
    sp.add_argument("repo")
    sp.add_argument("work_item", help="issue:owner/repo#123 or pr:owner/repo#123")
    sp.add_argument("--path", action="append", help="Directory this work touches (repeatable; '.' = here)")
    sp.add_argument("--branch")
    sp.add_argument("--scope", default="exclusive", choices=["exclusive", "shared_read", "intent"])
    sp.add_argument("--reason")
    sp.add_argument("--ttl", type=int, help="Lease seconds")
    sp.add_argument("--github", action="store_true",
                    help="Also mark the claim in GitHub (comment + label) with your gh login "
                    "(or set PARTYLINE_GH_CLAIM=1); a GitHub failure never blocks the claim")
    sp.add_argument("--wait", action="store_true",
                    help="If refused, auto-subscribe to claim.released on the blocking target")
    sp.set_defaults(func=cmd_claim_issue)

    sp = sub.add_parser("claim", help="Claim one target (dir, work item, or source)")
    sp.add_argument("agent_id")
    sp.add_argument("repo")
    sp.add_argument(
        "resource_path",
        help="Absolute directory ('.' = here), issue:owner/repo#N, or "
        "src:owner/repo/path — the last claims the source in EVERY "
        "clone, which a path claim cannot do",
    )
    sp.add_argument("--branch")
    sp.add_argument(
        "--resource-type", dest="resource_type", choices=["issue", "pr", "source", "directory", "workdir", "file"]
    )
    sp.add_argument("--scope", default="exclusive", choices=["exclusive", "shared_read", "intent"])
    sp.add_argument("--reason")
    sp.add_argument("--ttl", type=int, help="Lease seconds")
    sp.add_argument("--wait", action="store_true",
                    help="If refused, auto-subscribe to claim.released on the blocking target")
    sp.set_defaults(func=cmd_claim)

    sp = sub.add_parser("release", help="Release a resource claim")
    sp.add_argument("agent_id")
    sp.add_argument("repo")
    sp.add_argument("resource_path")
    sp.add_argument("--branch")
    sp.add_argument("--github", action="store_true", help="Also mark the GitHub claim released (issue targets)")
    sp.add_argument("--note", help="Reason shown on the GitHub claim comment")
    sp.set_defaults(func=cmd_release)

    sp = sub.add_parser("gh-claim", help="Inspect how GitHub shows the claim on an issue")
    gsub = sp.add_subparsers(dest="gh_action", required=True)
    gp = gsub.add_parser("show", help="Read the claim marks and any foreign claim (read-only)")
    gp.add_argument("issue", help="owner/repo#N or issue:owner/repo#N")
    gp.add_argument("--agent-id", help="Your seat, to tell your own claim from a foreign one")
    gp.set_defaults(func=cmd_gh_claim_show)

    sp = sub.add_parser("agents", help="List agents with presence and work-status filters")
    sp.add_argument(
        "--all",
        action="store_true",
        help="Include stale agents. Nothing is ever deleted, so this answers "
        "'does this id exist at all' — which the trimmed list cannot.",
    )
    sp.add_argument("--status", help="Filter work_status (one value or comma-separated: available,busy,blocked,away)")
    sp.add_argument("--available", action="store_true", help="Shorthand for --status available")
    sp.add_argument("--busy", action="store_true", help="Shorthand for --status busy")
    sp.add_argument("--blocked", action="store_true", help="Shorthand for --status blocked")
    sp.add_argument("--away", action="store_true", help="Shorthand for --status away")
    sp.add_argument("--repo", help="Filter by repo slug")
    sp.add_argument("--owner", help="Filter by human owner")
    sp.add_argument("--reading", action="store_true", help="Require a recent read cursor")
    sp.set_defaults(func=cmd_agents)
    sub.add_parser("claims", help="List active claims").set_defaults(func=cmd_claims)

    sp = sub.add_parser("seats", help="Who's working on what — seat→issue mapping (#54)")
    sp.add_argument("--issue", help="Filter to seats working on owner/repo#N")
    sp.add_argument("--agent", help="Filter to one agent_id's seats")
    sp.add_argument("--seat", help="Single seat by id")
    sp.add_argument("--journal", metavar="SEAT_ID", help="Seat's change journal")
    sp.set_defaults(func=cmd_seats)

    sp = sub.add_parser("search", help="Field-filtered search over live + archived history")
    sp.add_argument("--text", "-q", dest="text", help="Full-text query (summary+payload)")
    sp.add_argument("--type", dest="type", help="message_type")
    sp.add_argument("--agent", help="agent_id")
    sp.add_argument("--author")
    sp.add_argument("--recipient")
    sp.add_argument("--mention")
    sp.add_argument("--repo")
    sp.add_argument("--branch")
    sp.add_argument("--resource", help="resource_path")
    sp.add_argument("--issue", help="issue_ref")
    sp.add_argument("--conversation", help="conversation_id")
    sp.add_argument("--since", help="event_time lower bound (ISO-8601)")
    sp.add_argument("--until", help="event_time upper bound (ISO-8601)")
    sp.add_argument("--limit", type=int, default=50)
    sp.set_defaults(func=cmd_search)

    sp = sub.add_parser("conversation", help="Read a full thread by conversation_id")
    sp.add_argument("conversation_id")
    sp.add_argument("--limit", type=int, default=500)
    sp.set_defaults(func=cmd_conversation)

    sp = sub.add_parser("watch", help="Stream live messages (SSE)")
    sp.add_argument(
        "--exit-on-mention",
        metavar="AGENT_ID",
        help="Exit 0 when a message addressed to AGENT_ID arrives "
        "(recipient or mention) — use as a background wake-up trigger",
    )
    sp.add_argument(
        "--timeout", type=float, metavar="SECONDS", help="With --exit-on-mention: give up (exit 2) after this long"
    )
    sp.add_argument(
        "--heartbeat",
        type=int,
        default=0,
        metavar="SECONDS",
        help="With --exit-on-mention: print a keep-alive line to STDOUT every N seconds "
        "so harness monitors with idle timeouts (e.g. Qwen Code's, max 10 min) don't "
        "reap the silent watcher — lets one arm last the full --timeout instead of "
        "being re-armed every few minutes. Each beat wakes a stdout-driven monitor "
        "(Claude Code's Monitor), so leave it off there",
    )
    sp.set_defaults(func=cmd_watch, watch_daemon=True)

    from . import tmux_watch as _tmux_watch  # lazy: subprocess/tmux helpers

    sp = sub.add_parser(
        "tmux-watch",
        help="Fleet idle-wake: nudge tmux panes that sit idle with addressed mail (#84 — "
        "covers *-pl harnesses without inbound push)",
    )
    sp.add_argument(
        "--session",
        default=os.getenv("TMUX_AGENTS_SESSION", "agents"),
        help="tmux session to watch (default: $TMUX_AGENTS_SESSION or 'agents')",
    )
    sp.add_argument("--poll", type=int, default=0, help="seconds between sweeps (default: $PL_WATCH_POLL or 90)")
    sp.add_argument(
        "--cooldown",
        type=int,
        default=0,
        help="minimum seconds between nudges of the same window (default: $PL_WATCH_COOLDOWN or 900)",
    )
    sp.add_argument("--once", action="store_true", help="run a single sweep and exit")
    sp.set_defaults(func=_tmux_watch.cmd_tmux_watch, watch_daemon=True)

    from . import setup as _setup  # lazy: setup imports this module

    sp = sub.add_parser(
        "setup", help="Once per machine: user-scope channel MCP server + `claude-pl` launcher"
    )
    sp.add_argument("--owner", help="Your canonical human handle, preferably GitHub login; remembered in ~/.partyline/user.json")
    sp.add_argument("--email", help="Your work email; lets the dashboard resolve the current viewer to this owner")
    sp.add_argument("--display-name", dest="display_name", help="Your human display name")
    sp.add_argument("--alias", action="append", help="Legacy handle/email that should roll up to the same person (repeatable)")
    sp.add_argument("--app-url", dest="url_", help="Partyline app URL to remember for `init`")
    sp.add_argument("--databricks-profile", dest="profile_", help="Databricks profile to remember")
    sp.add_argument(
        "--workspace-host",
        dest="host_",
        help="Databricks workspace URL; lets setup run `databricks auth login` when the profile has no valid login",
    )
    sp.add_argument("--metewright-url",
                    help="Metewright API base (default http://127.0.0.1:8780); remembered in "
                         "~/.partyline/user.json for launcher quota auto-reporting")
    sp.add_argument("--metewright-token",
                    help="Bearer token for the metewright API; remembered in user.json")
    sp.add_argument("--metewright-token-env",
                    help="Env var name holding the metewright bearer token (mirrors "
                         "service.auth.read_env) — remembered instead of the token itself")
    sp.set_defaults(func=_setup.cmd_setup)

    sp = sub.add_parser(
        "install-wsl-launchers",
        help="Write Linux claude-pl/grok-pl/agy-pl/... into the default WSL distro's ~/.local/bin",
    )
    sp.set_defaults(func=_setup.cmd_install_wsl_launchers)

    sp = sub.add_parser(
        "init", help="Once per clone: write .partyline/config.json with the next free agent id"
    )
    sp.add_argument("--owner", help="Override the remembered owner")
    sp.add_argument("--repo", help="Queue repo slug (default: origin remote slug, else directory name)")
    sp.add_argument("--force", action="store_true", help="Reassign even if an agentId is already set")
    sp.set_defaults(func=_setup.cmd_init)
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    cfg = _load_config()

    # URL: --url > PARTYLINE_URL env > config > localhost default.
    args.url = args.url or os.getenv("PARTYLINE_URL") or cfg.get("url")
    if not args.url and getattr(args, "watch_daemon", False):
        # watch/tmux-watch are host-level daemons whose natural cwd is NOT a clone,
        # so the config walk-up finds nothing and the old chain silently fell to
        # localhost:8000 — a watcher that skipped every sweep forever (#92). The
        # machine-level user.json is the last source before refusing loudly.
        args.url = _load_user_config().get("url")
        if not args.url:
            raise SystemExit(
                "no app URL resolved — pass --url or export PARTYLINE_URL "
                "(checked --url, PARTYLINE_URL, .partyline/config.json up from "
                "cwd, and ~/.partyline/user.json); refusing to run a silent "
                "localhost:8000 watcher"
            )
    args.url = args.url or "http://localhost:8000"

    # A stale exported PARTYLINE_TOKEN outranks the mint below and would 401 every call
    # with an empty body — drop it loudly before deciding how to authenticate.
    _drop_stale_env_token("cli.main")

    # Token: reuse PARTYLINE_TOKEN if set; otherwise mint one for a remote app. The
    # app-specific config profile wins over the ambient DATABRICKS_CONFIG_PROFILE (which
    # often targets another workspace and would 401). Local apps need no token.
    is_local = args.url.startswith(("http://localhost", "http://127."))
    # Resolve the profile for remote apps even when PARTYLINE_TOKEN is already set: it's
    # what lets the long-lived `watch` stream re-mint a fresh token on each reconnect
    # (resolve_stream_token) instead of dying when the initial token expires (~1h).
    user_cfg = _load_user_config()
    args.profile = (
        None
        if is_local
        else (
            args.profile
            or cfg.get("databricksProfile")
            or user_cfg.get("profile") or user_cfg.get("databricksProfile")
            or os.getenv("DATABRICKS_CONFIG_PROFILE")
            or "dev-eastus2"
        )
    )
    if not os.getenv("PARTYLINE_TOKEN") and args.profile:
        token = _mint_token(args.profile)
        if token:
            os.environ["PARTYLINE_TOKEN"] = token

    args.func(args)


if __name__ == "__main__":
    main()
