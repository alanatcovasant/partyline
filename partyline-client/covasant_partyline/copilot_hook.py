"""GitHub Copilot CLI hooks: session digest, per-prompt + idle-notification peek, and a stop gate.

Copilot reads hook config from `~/.copilot/hooks/*.json` (or `$COPILOT_HOME/hooks/`); each entry runs
`<py> -m covasant_partyline.copilot_hook <event>` so the event name comes from argv — the payload's
field name has varied across builds (`hookEventName` vs `hook_event_name`).

- `sessionStart` injects the traffic digest as flat `{"additionalContext": ...}` (Copilot's shape —
  VS Code's `hookSpecificOutput` wrapper is not honored here).
- `userPromptSubmitted` peeks unread and injects the same envelope before each turn.
- `notification` fires asynchronously on completion/idle; its `additionalContext` lands as a user
  message and can start agent processing while the session is idle — the closest thing Copilot has
  to a channel push.
- `agentStop` is the wake gate: addressed mail returns `{"decision": "block", "reason": ...}` which
  forces another turn (Copilot caps it at 8 consecutive blocks; `stop_hook_active` in the payload
  marks a forced turn, and `_unseen` dedup keeps the same mail from blocking twice).
"""

from __future__ import annotations

import io
import json
import os
import sys


def main() -> None:
    raw = sys.stdin.read()
    event = sys.argv[1] if len(sys.argv) > 1 else None
    if not event:
        try:
            payload = json.loads(raw or "{}")
            if isinstance(payload, dict):
                event = payload.get("hookEventName") or payload.get("hook_event_name")
        except ValueError:
            return
    if event == "sessionStart":
        from . import hook

        os.environ["PARTYLINE_HOOK_FORMAT"] = "copilot"
        sys.argv = ["covasant_partyline.hook"]
        hook.main()
    elif event in ("userPromptSubmitted", "notification"):
        from . import check_unread

        os.environ["PARTYLINE_HOOK_FORMAT"] = "copilot"
        sys.stdin = io.StringIO(raw)
        check_unread.main()
    elif event == "agentStop":
        from . import check_unread

        os.environ["PARTYLINE_HOOK_FORMAT"] = "copilot_stop"
        sys.stdin = io.StringIO(raw)
        check_unread.main()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # A hook failure must never break the agent's turn.
    sys.exit(0)
