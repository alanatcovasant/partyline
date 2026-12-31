"""CLI tests for `partyline alert` (#145)."""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from covasant_partyline import alert, cli


def _parse(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="https://example.test")
    sub = parser.add_subparsers(dest="cmd", required=True)
    alert.add_parser(sub)
    return parser.parse_args(argv)


def test_alert_set_test_failures(monkeypatch):
    calls = []

    def fake(method, url, path, body=None, headers=None):
        calls.append((method, path, body))
        return {"ok": True}

    monkeypatch.setattr(cli, "_request", fake)
    monkeypatch.setattr(cli, "_print", lambda obj: None)
    monkeypatch.setattr(alert, "_agent", lambda args: "boss_1")
    monkeypatch.setattr(alert, "_decision_headers", lambda agent: {"X-Partyline-Decision-Key": "pldk_x"})

    alert.command(_parse(["alert", "set", "--scope", "all", "--webhook-url", "https://hooks.test/x"]))
    assert calls[-1][0] == "PUT" and calls[-1][1] == "/api/alerts/rules/boss_1"
    assert calls[-1][2]["scope"] == "all"

    alert.command(_parse(["alert", "test"]))
    assert calls[-1][0] == "POST" and calls[-1][1] == "/api/alerts/test"

    alert.command(_parse(["alert", "failures"]))
    assert calls[-1][0] == "GET" and calls[-1][1] == "/api/alerts/failures?limit=50"
