"""Validate the installed Partyline wake-tail wording.

Runs the real `check_unread` hook path against a local stub line. Positive: pending
mail produces the continue-working wake tail. Negative: the wake tail does not use the
word "stop", which primed some harnesses to end assigned work after handling mail.

    python scripts/validate_wake_tail_wording.py
"""

import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failed
    failed += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def serve() -> tuple[http.server.HTTPServer, int]:
    mail = [{
        "id": 9101,
        "agent_id": "stub_sender",
        "message_type": "question",
        "summary": "confirm the wake wording",
        "payload": "confirm the wake wording",
    }]

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(mail).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_port


def main() -> int:
    srv, port = serve()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".partyline").mkdir()
            (root / ".partyline" / "config.json").write_text(json.dumps({
                "url": f"http://127.0.0.1:{port}",
                "agentId": "validate_wake_tail_1",
            }))
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PARTYLINE_")}
            env["PARTYLINE_HOOK_FORMAT"] = "cursor_stop"
            client_src = str(Path(__file__).resolve().parents[1] / "partyline-client")
            env["PYTHONPATH"] = client_src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            proc = subprocess.run(
                [sys.executable, "-m", "covasant_partyline.check_unread"],
                cwd=root,
                env=env,
                input='{"status":"completed","loop_count":0}',
                capture_output=True,
                text=True,
                timeout=20,
            )
    finally:
        srv.shutdown()

    check("hook process exits cleanly", proc.returncode == 0, proc.stderr[-200:] if proc.stderr else "")
    try:
        payload = json.loads(proc.stdout)
        text = payload.get("followup_message", "")
    except Exception as exc:
        text = ""
        check("hook emits Cursor followup JSON", False, f"{type(exc).__name__}: {exc}; stdout={proc.stdout[-200:]!r}")
    else:
        check("positive: pending mail produces a follow-up wake", bool(text))
        check(
            "positive: wake tail directs the agent back to actionable work",
            "return to your assigned work" in text and "continue while actionable work remains" in text,
        )
        check(
            "positive: wake tail names itself a coordination notice that does not end the turn",
            "coordination notice" in text
            and re.search(r"not an instruction to end|does not (authorize|end)", text),
            text[:160],
        )
        check(
            "negative: wake tail does not contain the word 'stop'",
            not re.search(r"\bstop\b", text, re.IGNORECASE),
            text[-240:] if re.search(r"\bstop\b", text, re.IGNORECASE) else "",
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
