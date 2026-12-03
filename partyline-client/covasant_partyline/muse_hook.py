"""Muse Code CLI session digest, unread peek, and Stop gate.

Muse Code's hook contract (verified on Muse Code 1.4.25): `~/.config/muse/settings.json`
carries `"schema_version": 1` and `"hooks": {<Event>: [{"hooks": [{"type": "command", ...}]}]}`.
Each invocation receives a JSON payload on stdin with `hook_event_name`, `cwd`, `session_id`,
and (for `Stop`) `stop_hook_active`. Context injection for `SessionStart` and `UserPromptSubmit`
uses `{"hookSpecificOutput": {"hookEventName": ..., "additionalContext": ...}}` (the `qwen`
emit format), and `Stop` blocks with `{"decision": "block", "reason": ...}` (the `devin_stop`
emit format, honoring `stop_hook_active` and deduplicating via `_unseen`).

Hooks are installed user-wide in `~/.config/muse/settings.json` by `muse-pl`; all three events
map to this module and dispatch below.
"""

from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path


def main() -> None:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw or "{}")
    except ValueError:
        return
    if not isinstance(payload, dict):
        return
    event = payload.get("hook_event_name")
    cwd = payload.get("cwd")
    old_cwd = None
    if isinstance(cwd, str) and Path(cwd).is_absolute() and Path(cwd).is_dir():
        old_cwd = os.getcwd()
        os.chdir(cwd)
    try:
        if event == "SessionStart":
            from . import hook

            os.environ["PARTYLINE_HOOK_FORMAT"] = "qwen"
            sys.argv = ["covasant_partyline.hook"]
            hook.main()
        elif event in ("UserPromptSubmit", "Stop"):
            from . import check_unread

            os.environ["PARTYLINE_HOOK_FORMAT"] = "qwen" if event == "UserPromptSubmit" else "devin_stop"
            sys.stdin = io.StringIO(raw)
            check_unread.main()
    finally:
        if old_cwd:
            os.chdir(old_cwd)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # A hook failure must never break the agent's turn.
    sys.exit(0)
