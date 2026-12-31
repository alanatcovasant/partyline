"""Teams webhook alerts for decision makers (#145)."""
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading

import pytest

from test_deciders import HEADER, d  # noqa: F401
from test_questions import q  # noqa: F401


@pytest.fixture()
def receiver():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append(json.loads(body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"1")

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}/hook", received
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.anyio
async def test_decision_question_alerts_once_and_ordinary_does_not(d, receiver):
    from app import db

    hook_url, received = receiver
    try:
        # Configure boss rule to hit local mock receiver
        res = await d.client.put(
            f"/api/alerts/rules/{d.boss}",
            json={"agent_id": d.boss, "enabled": True, "scope": "decisions", "webhook_url": hook_url},
            headers={HEADER: d.key},
        )
        assert res.status_code == 200, res.text

        # Ordinary question produces NO alert
        await d.ask(agent_id=d.a, recipient=d.boss, needs_decision=False)
        assert len(received) == 0

        # Decision question produces EXACTLY ONE alert with recommendation and link
        dq = await d.ask(agent_id=d.a, recipient=d.boss, needs_decision=True)
        assert len(received) == 1
        assert f"#{dq['id']}" in received[0]["title"]
        assert "Yes" in received[0]["text"]

        # Test alert arrives
        tr = await d.client.post(
            "/api/alerts/test",
            json={"agent_id": d.boss},
            headers={HEADER: d.key},
        )
        assert tr.status_code == 200 and tr.json()["state"] == "sent"
        assert len(received) == 2

        # Failing webhook NEVER blocks asking; failure is recorded for admins
        await d.client.put(
            f"/api/alerts/rules/{d.boss}",
            json={"agent_id": d.boss, "enabled": True, "scope": "decisions", "webhook_url": "http://127.0.0.1:1/bad"},
            headers={HEADER: d.key},
        )
        dq2 = await d.ask(agent_id=d.a, recipient=d.boss, needs_decision=True)
        assert dq2["id"] > 0
        fails = (await d.client.get("/api/alerts/failures")).json()
        assert any(f["question_id"] == dq2["id"] and f["state"] == "failed" for f in fails)
    finally:
        with db.get_pool().connection() as conn:
            conn.execute("DELETE FROM alert_deliveries WHERE recipient = %s", (d.boss,))
            conn.execute("DELETE FROM alert_rules WHERE agent_id = %s", (d.boss,))
            conn.commit()


def test_quiet_hours_and_burst_combine():
    from app import question_alerts

    prof = {"quiet_hours_start": "22:00", "quiet_hours_end": "08:00", "timezone": "UTC"}
    assert question_alerts.in_quiet_hours(prof, datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc)) is True
    assert question_alerts.in_quiet_hours(prof, datetime(2026, 12, 31, 6, 30, tzinfo=timezone.utc)) is True
    assert question_alerts.in_quiet_hours(prof, datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)) is False

    card = question_alerts.build_teams_payload([
        {"id": 1, "question": "Q1?", "recommendation": "A", "needs_decision": True},
        {"id": 2, "question": "Q2?", "recommendation": "B", "needs_decision": True},
    ], "https://example.test")
    assert "2 Partyline questions waiting" in card["title"]
    assert "#1" in card["text"] and "#2" in card["text"]
