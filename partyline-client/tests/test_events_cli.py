"""CLI tests for `partyline subscribe|subscriptions|unsubscribe|emit|events`, `--wait`, and `--watch`."""

from __future__ import annotations

import json

from covasant_partyline import cli


def test_subscribe_and_emit_cli_build_expected_payloads(monkeypatch, capsys):
    calls = []

    def fake_request(method, url, path, body=None):
        calls.append((method, path, body))
        return {"ok": True}

    monkeypatch.setattr(cli, "_request", fake_request)
    monkeypatch.setattr(cli, "resolve_agent_id", lambda: "alan_aura_1")

    cli.main([
        "--url", "http://localhost:8000",
        "subscribe", "deploy.completed",
        "--target", "dev-eastus2",
        "--issue", "covasant/Aura#6793",
        "--sha", "abc1234",
        "--note", "Run 6793 validator",
    ])
    assert calls[-1][0] == "POST"
    assert calls[-1][1] == "/api/subscriptions"
    assert calls[-1][2] == {
        "agent_id": "alan_aura_1",
        "event_type": "deploy.completed",
        "filter": {
            "target": "dev-eastus2",
            "repo": "covasant/Aura",
            "issue": 6793,
            "commit_sha": "abc1234",
        },
        "once": True,
        "notify_self": False,
        "ttl_seconds": 86400,
        "note": "Run 6793 validator",
        "check_satisfied": True,
    }

    cli.main([
        "--url", "http://localhost:8000",
        "emit", "deploy.completed",
        "--source", "deploy.sh",
        "--target", "dev-eastus2",
        "--repo", "covasant/Aura",
        "--issues", "6793,6801",
        "--build", "build.20261201.1401",
        "--idempotency-key", "deploy:dev-eastus2:build.20261201.1401",
    ])
    assert calls[-1][0] == "POST"
    assert calls[-1][1] == "/api/events"
    assert calls[-1][2]["attributes"]["issues"] == [6793, 6801]
    assert calls[-1][2]["attributes"]["build_stamp"] == "build.20261201.1401"
    assert calls[-1][2]["idempotency_key"] == "deploy:dev-eastus2:build.20261201.1401"
    capsys.readouterr()


def test_claim_wait_auto_subscribes_when_refused(monkeypatch, capsys):
    calls = []

    def fake_request(method, url, path, body=None):
        calls.append((method, path, body))
        if path == "/api/claims/work-item":
            return {
                "acquired": False,
                "claims": [],
                "blocker": {"agent_id": "alan_aura_2", "resource_path": "src:covasant/aura/ingestion"},
            }
        if path == "/api/subscriptions":
            return {"already_satisfied": False, "subscription": {"id": "sub-123"}}
        raise AssertionError(path)

    monkeypatch.setattr(cli, "_request", fake_request)

    cli.main([
        "--url", "http://localhost:8000",
        "claim-issue", "alan_aura_1", "covasant/Aura", "issue:covasant/aura#6793",
        "--path", "src:covasant/aura/ingestion",
        "--wait",
    ])
    out = json.loads(capsys.readouterr().out)
    assert out["acquired"] is False
    assert out["wait_subscription"]["subscription"]["id"] == "sub-123"
    assert calls[-1][1] == "/api/subscriptions"
    assert calls[-1][2]["event_type"] == "claim.released"
    assert calls[-1][2]["filter"] == {"target": "src:covasant/aura/ingestion"}


def test_vq_enqueue_watch_auto_subscribes_to_deploy(monkeypatch, capsys):
    calls = []

    def fake_request(method, url, path, body=None):
        calls.append((method, path, body))
        if path == "/api/vq/items":
            return {"id": "vq-1", "issue_ref": "covasant/Aura#6793", "target": "dev-eastus2", "state": "pending"}
        if path == "/api/subscriptions":
            return {"already_satisfied": False, "subscription": {"id": "sub-vq-1"}}
        raise AssertionError(path)

    monkeypatch.setattr(cli, "_request", fake_request)
    monkeypatch.setattr(cli, "resolve_agent_id", lambda: "alan_aura_1")

    cli.main([
        "--url", "http://localhost:8000",
        "vq", "enqueue",
        "--issue", "covasant/Aura#6793",
        "--target", "dev-eastus2",
        "--script", "python scripts/validate/6793.py",
        "--watch",
    ])
    out = json.loads(capsys.readouterr().out)
    assert out["watch_subscription"]["subscription"]["id"] == "sub-vq-1"
    assert calls[-1][1] == "/api/subscriptions"
    assert calls[-1][2]["event_type"] == "deploy.completed"
    assert calls[-1][2]["filter"] == {"target": "dev-eastus2", "repo": "covasant/Aura", "issue": 6793}
