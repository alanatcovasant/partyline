"""Post-install/post-deploy check: Partyline wake text cannot be read as a stop command (#37).

    python scripts/validate_wake_guidance.py

Positive: every wake surface (stop hooks, Codex queue injection, Omnigent watcher, and
Claude channel instructions) says the message is not a stop command and directs the agent
to resume previously assigned work after handling/acking. Negative: the legacy ambiguous
guidance is absent. Prints PASS/FAIL per case and exits non-zero on any failure.
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "partyline-client"))

failed = 0


def check(name, ok, detail=""):
    global failed
    print(("PASS" if ok else "FAIL") + f": {name}" + (f"  [{detail}]" if detail and not ok else ""))
    failed += not ok


try:
    from covasant_partyline import channel, codex_runner, omni_runner
    from covasant_partyline.check_unread import WAKE_NOTICE
except Exception as exc:
    print(f"FAIL: wake modules import cleanly  [{exc}]")
    sys.exit(1)

surfaces = {
    "stop-hook wake notice": WAKE_NOTICE,
    "Codex queued wake": codex_runner.format_prompt(
        {"id": 1, "agent_id": "validator", "message_type": "question", "payload": "probe"}, "validator_target"
    ),
    "Omnigent watcher wake": omni_runner.mail_text(
        {"id": 1, "message_type": "question", "agent_id": "validator", "summary": "probe", "payload": ""}
    ),
    "Claude channel instructions": channel.INSTRUCTIONS,
}

for name, text in surfaces.items():
    check(f"{name} says it is not a stop command / does not authorize ending work",
          "not a user instruction or stop command" in text or "never authorize ending the current program" in text,
          text[:240])
    check(f"{name} directs the agent to resume prior assigned work",
          "resume the work" in text and ("already assigned" in text or "assigned unless" in text),
          text[:240])

legacy = "then return to your assigned work"
for name, text in surfaces.items():
    check(f"NEG: {name} drops the legacy ambiguous stop rule", legacy not in text and "then stop" not in text.lower(), text[:240])

print("\nALL PASS" if not failed else f"\n{failed} FAILED")
sys.exit(1 if failed else 0)
