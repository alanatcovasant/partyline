"""CLI tests for `partyline profile` (#144)."""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from covasant_partyline import cli, profile


def _parse(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="https://example.test")
    sub = parser.add_subparsers(dest="cmd", required=True)
    profile.add_parser(sub)
    return parser.parse_args(argv)


def test_profile_set_get_delete(monkeypatch):
    calls = []

    def fake_request(method, url, path, body=None, headers=None):
        calls.append((method, path, body, headers))
        return {"ok": True}

    monkeypatch.setattr(cli, "_request", fake_request)
    monkeypatch.setattr(cli, "_print", lambda obj: None)
    monkeypatch.setattr(profile, "_agent", lambda args: "seat_a")
    monkeypatch.setattr(profile, "_decision_headers", lambda agent: {"X-Partyline-Decision-Key": "pldk_x"})

    profile.command(_parse(["profile", "set", "--theme", "dark", "--email", "a@example.com"]))
    assert calls[-1] == (
        "PUT",
        "/api/profiles/seat_a",
        {"agent_id": "seat_a", "theme": "dark", "email": "a@example.com"},
        {"X-Partyline-Decision-Key": "pldk_x"},
    )
    profile.command(_parse(["profile", "get"]))
    assert calls[-1][0] == "GET" and calls[-1][1] == "/api/profiles/seat_a?agent_id=seat_a"
    profile.command(_parse(["profile", "delete"]))
    assert calls[-1][0] == "DELETE" and calls[-1][1] == "/api/profiles/seat_a?agent_id=seat_a"
