"""CLI tests for `partyline admin-seat` (#143)."""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from covasant_partyline import admin_seat, cli


def _parse(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="https://example.test")
    sub = parser.add_subparsers(dest="cmd", required=True)
    admin_seat.add_parser(sub)
    return parser.parse_args(argv)


def test_list_builds_query(monkeypatch):
    seen = {}

    def fake_request(method, url, path, body=None, headers=None):
        seen["call"] = (method, path, body, headers)
        return []

    monkeypatch.setattr(cli, "_request", fake_request)
    monkeypatch.setattr(cli, "_print", lambda obj: None)
    args = _parse(["admin-seat", "list", "--state", "retired", "--owner", "alan"])
    admin_seat.command(args)
    assert seen["call"][0] == "GET"
    assert "/api/admin/seats?" in seen["call"][1]
    assert "state=retired" in seen["call"][1]
    assert "owner=alan" in seen["call"][1]


def test_block_and_release_claim_send_proof(monkeypatch):
    calls = []

    def fake_request(method, url, path, body=None, headers=None):
        calls.append((method, path, body, headers))
        return {"ok": True}

    monkeypatch.setattr(cli, "_request", fake_request)
    monkeypatch.setattr(cli, "_print", lambda obj: None)
    monkeypatch.setattr(admin_seat, "_agent", lambda args: "chief_1")
    monkeypatch.setattr(admin_seat, "_decision_headers", lambda agent: {"X-Partyline-Decision-Key": "pldk_test"})

    admin_seat.command(_parse(["admin-seat", "block", "seat_a", "--reason", "looping"]))
    assert calls[-1] == (
        "POST",
        "/api/admin/seats/seat_a/block",
        {"agent_id": "chief_1", "reason": "looping"},
        {"X-Partyline-Decision-Key": "pldk_test"},
    )

    admin_seat.command(_parse(["admin-seat", "release-claim", "seat_a", "--path", "issue:o/r#1", "--reason", "stale"]))
    assert calls[-1] == (
        "POST",
        "/api/admin/seats/seat_a/release-claim",
        {"agent_id": "chief_1", "resource_path": "issue:o/r#1", "claim_id": None, "reason": "stale"},
        {"X-Partyline-Decision-Key": "pldk_test"},
    )
