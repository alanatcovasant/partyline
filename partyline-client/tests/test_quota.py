"""`partyline quota` — metewright snapshot normalization and fallbacks (#101)."""
import types
from unittest import mock

import pytest

from covasant_partyline import cli


MW_QUOTAS = {
    "quotas": {
        "seats": [
            {
                "identity": {"provider": "claude", "account": "default", "seat": "primary"},
                "state": "available",
                "freshness": {"fresh": True, "age_seconds": 2.0},
                "windows": [
                    {"window_label": "five_hour", "unit": "percent", "used": 13.0,
                     "limit": 100.0, "remaining": 87.0, "state": "available",
                     "reset_at": "2026-12-17T03:00:00Z"},
                    {"window_label": "weekly", "unit": "percent", "used": 38.0,
                     "limit": 100.0, "remaining": 62.0, "state": "available",
                     "reset_at": "2026-12-22T00:00:00Z"},
                ],
            },
            {
                "identity": {"provider": "perplexity", "account": "default", "seat": "primary"},
                "state": "unknown",
                "freshness": {"fresh": False},
                "windows": [],
            },
        ]
    }
}


def test_quota_snapshot_normalizes_metewright_payload():
    snap = cli._quota_snapshot(MW_QUOTAS)
    assert snap["schema"] == "partyline.quota.v1" and snap["source"] == "metewright"
    assert snap["observed_at"]
    assert len(snap["seats"]) == 2
    seat = snap["seats"][0]
    assert seat["provider"] == "claude" and seat["seat"] == "primary"
    assert seat["state"] == "available" and seat["fresh"] is True
    assert seat["windows"][0] == {"label": "five_hour", "unit": "percent",
                                "remaining": 87.0, "state": "available",
                                "reset_at": "2026-12-17T03:00:00Z"}
    # unknown/stale seats carry their state verbatim — never upgraded
    assert snap["seats"][1]["state"] == "unknown" and snap["seats"][1]["fresh"] is False


def test_quota_snapshot_tolerates_empty_and_missing_sections():
    assert cli._quota_snapshot({})["seats"] == []
    assert cli._quota_snapshot({"quotas": {}})["seats"] == []


def test_metewright_absent_returns_none():
    with mock.patch("shutil.which", return_value=None):
        assert cli._metewright_quotas() is None


def test_metewright_failure_exits_loudly():
    proc = types.SimpleNamespace(returncode=1, stderr="auth_expired", stdout="")
    with mock.patch("shutil.which", return_value="/usr/bin/metewright"), \
            mock.patch.object(cli.subprocess, "run", return_value=proc), \
            pytest.raises(SystemExit, match="auth_expired"):
        cli._metewright_quotas()


def test_cmd_quota_without_metewright_refuses_with_hint():
    args = types.SimpleNamespace(agent_id="x", subscription=None, clear=False)
    with mock.patch.object(cli, "_metewright_quotas", return_value=None), \
            pytest.raises(SystemExit, match="--subscription"):
        cli.cmd_quota(args)


def test_cmd_quota_pushes_manual_label(capsys):
    sent = {}

    def fake_request(method, url, path, body):
        sent.update({"method": method, "path": path, "body": body})
        return {"ok": True}

    args = types.SimpleNamespace(agent_id="me 1", subscription="Devin Pro", clear=False, url="http://x")
    with mock.patch.object(cli, "_request", fake_request):
        cli.cmd_quota(args)
    assert sent["method"] == "PATCH" and sent["path"] == "/api/agents/me%201/quota"
    assert sent["body"]["quota"]["source"] == "manual"
    assert sent["body"]["quota"]["subscription"] == "Devin Pro"


def test_cmd_quota_clear_sends_null():
    sent = {}
    args = types.SimpleNamespace(agent_id="me", subscription=None, clear=True, url="http://x")
    with mock.patch.object(cli, "_request", lambda m, u, p, b: sent.update(body=b) or {}):
        cli.cmd_quota(args)
    assert sent["body"] == {"quota": None}
