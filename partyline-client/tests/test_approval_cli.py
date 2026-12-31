"""CLI tests for `partyline approval` (#147)."""
import argparse
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from covasant_partyline import approval, cli


def _parse(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="https://example.test")
    sub = parser.add_subparsers(dest="cmd", required=True)
    approval.add_parser(sub)
    return parser.parse_args(argv)


def test_check_fails_closed_on_error(monkeypatch):
    def boom(method, url, path, body=None, headers=None):
        raise RuntimeError("unreachable")

    monkeypatch.setattr(cli, "_request", boom)
    with pytest.raises(SystemExit) as exc:
        approval.command(_parse(["approval", "check", "--action", "deploy", "--target", "dev", "--commit", "abc"]))
    assert exc.value.code == 1


def test_request_and_check_ok(monkeypatch):
    calls = []

    def fake(method, url, path, body=None, headers=None):
        calls.append((method, path, body))
        return {"ok": True}

    monkeypatch.setattr(cli, "_request", fake)
    monkeypatch.setattr(cli, "_print", lambda obj: None)
    monkeypatch.setattr(approval, "_agent", lambda args: "seat_a")

    approval.command(_parse(["approval", "request", "--action", "deploy", "--target", "dev", "--commit", "abc"]))
    assert calls[-1][0] == "POST" and calls[-1][1] == "/api/approvals"
    assert calls[-1][2]["commit_sha"] == "abc"
    approval.command(_parse(["approval", "check", "--action", "deploy", "--target", "dev", "--commit", "abc"]))
    assert calls[-1][0] == "POST" and calls[-1][1] == "/api/approvals/check"
