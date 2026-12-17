"""`partyline quota` — metewright snapshot normalization and fallbacks (#101)."""
import types
from unittest import mock

import pytest

from covasant_partyline import cli


# Real `metewright quotas --json` shape: one flat row per (seat, window).
MW_QUOTAS = {
    "quotas": {
        "seats": [
            {"seat": "claude/default/primary", "state": "available",
             "window": "PT5H/5h", "quota": "87.0/100.0 percent (13% used)",
             "reset_at": "2026-12-17T03:00:00Z", "avail": "2026-12-17T03:00:00Z",
             "freshness": "fresh", "observations": 42},
            {"seat": "claude/default/primary", "state": "available",
             "window": "P7D/weekly", "quota": "62.0/100.0 percent (38% used)",
             "reset_at": "2026-12-22T00:00:00Z", "avail": "2026-12-22T00:00:00Z",
             "freshness": "fresh", "observations": 42},
            {"seat": "perplexity/default/primary", "state": "unknown",
             "window": "PT5H/5h", "quota": "0.0/100.0 percent (0% used)",
             "reset_at": None, "avail": None,
             "freshness": "stale", "observations": 0},
        ]
    }
}


def test_quota_snapshot_normalizes_metewright_payload():
    snap = cli._quota_snapshot(MW_QUOTAS)
    assert snap["schema"] == "partyline.quota.v1" and snap["source"] == "metewright"
    assert snap["observed_at"]
    assert len(snap["seats"]) == 2
    seat = next(s for s in snap["seats"] if s["provider"] == "claude")
    assert seat["seat"] == "primary" and seat["account"] == "default"
    assert seat["state"] == "available" and seat["fresh"] is True
    assert seat["windows"][0] == {"label": "PT5H/5h", "unit": "percent",
                                "remaining": 87.0, "state": "available",
                                "reset_at": "2026-12-17T03:00:00Z"}
    # unknown/stale seats carry their state verbatim — never upgraded
    other = next(s for s in snap["seats"] if s["provider"] == "perplexity")
    assert other["state"] == "unknown" and other["fresh"] is False


def test_quota_snapshot_tolerates_empty_and_missing_sections():
    assert cli._quota_snapshot({})["seats"] == []
    assert cli._quota_snapshot({"quotas": {}})["seats"] == []


def test_metewright_absent_returns_none():
    with mock.patch.object(cli, "_metewright_api_quotas", return_value=None), \
            mock.patch("shutil.which", return_value=None):
        assert cli._metewright_quotas() is None


def test_metewright_api_is_the_fast_path():
    """A serving API answers without ever spawning `metewright quotas` — the
    launcher path must never trigger a collect cycle."""
    with mock.patch.object(cli, "_metewright_api_quotas",
                           return_value={"quotas": {"seats": [1]}}), \
            mock.patch.object(cli.subprocess, "run",
                              side_effect=AssertionError("binary must not run")):
        assert cli._metewright_quotas() == {"quotas": {"seats": [1]}}


def test_metewright_api_down_falls_back_to_binary():
    proc = types.SimpleNamespace(returncode=0, stderr="", stdout='{"quotas": {"seats": []}}')
    with mock.patch.object(cli, "_metewright_api_quotas", return_value=None), \
            mock.patch("shutil.which", return_value="/usr/bin/metewright"), \
            mock.patch.object(cli.subprocess, "run", return_value=proc):
        assert cli._metewright_quotas() == {"quotas": {"seats": []}}


def test_metewright_partial_probe_failure_still_pushes():
    """rc!=0 with valid JSON = some probes errored; their seats carry state=unknown
    and must ship — refusing would hide real evidence."""
    proc = types.SimpleNamespace(returncode=2, stderr="codex auth_expired", stdout='{"quotas": {"seats": []}}')
    with mock.patch.object(cli, "_metewright_api_quotas", return_value=None), \
            mock.patch("shutil.which", return_value="/usr/bin/metewright"), \
            mock.patch.object(cli.subprocess, "run", return_value=proc):
        assert cli._metewright_quotas() == {"quotas": {"seats": []}}


def test_metewright_unparseable_output_exits_loudly():
    proc = types.SimpleNamespace(returncode=1, stderr="boom", stdout="not json")
    with mock.patch.object(cli, "_metewright_api_quotas", return_value=None), \
            mock.patch("shutil.which", return_value="/usr/bin/metewright"), \
            mock.patch.object(cli.subprocess, "run", return_value=proc), \
            pytest.raises(SystemExit, match="boom"):
        cli._metewright_quotas()


class _FakeResp:
    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def read(self):
        return self._payload


def _capture_urlopen(seen):
    def fake(req, timeout=None):
        seen["url"] = req.full_url if hasattr(req, "full_url") else req
        seen["auth"] = req.headers.get("Authorization") if hasattr(req, "headers") else None
        return _FakeResp(b'{"seats": []}')
    return fake


def test_api_quotas_wraps_the_v1_response():
    with mock.patch.object(cli.urllib.request, "urlopen",
                           return_value=_FakeResp(b'{"seats": []}')):
        assert cli._metewright_api_quotas() == {"quotas": {"seats": []}}


def test_metewright_url_resolution_order(monkeypatch):
    monkeypatch.delenv("METEWRIGHT_URL", raising=False)
    monkeypatch.setattr(cli, "_load_user_config", lambda: {"metewrightUrl": "http://user-host:8780/"})
    # flag-less: clone cfg beats user cfg beats default
    assert cli.resolve_metewright_url({"metewrightUrl": "http://clone:8780"}) == "http://clone:8780"
    assert cli.resolve_metewright_url({}) == "http://user-host:8780"
    monkeypatch.setattr(cli, "_load_user_config", lambda: {})
    assert cli.resolve_metewright_url({}) == cli._METEWRIGHT_API_DEFAULT
    monkeypatch.setenv("METEWRIGHT_URL", "http://env:8780/")
    assert cli.resolve_metewright_url({"metewrightUrl": "http://clone:8780"}) == "http://env:8780"


def test_metewright_token_resolution_order(monkeypatch):
    monkeypatch.delenv("METEWRIGHT_TOKEN", raising=False)
    monkeypatch.delenv("MW_READ_TOK", raising=False)
    monkeypatch.setattr(cli, "_load_user_config", lambda: {"metewrightTokenEnv": "MW_READ_TOK"})
    monkeypatch.setenv("MW_READ_TOK", "tok-from-env")
    assert cli._metewright_token({}) == "tok-from-env"
    assert cli._metewright_token({"metewrightToken": "tok-cfg"}) == "tok-cfg"
    monkeypatch.setenv("METEWRIGHT_TOKEN", "tok-env")
    assert cli._metewright_token({"metewrightToken": "tok-cfg"}) == "tok-env"


def test_api_quotas_sends_bearer_and_uses_configured_url(monkeypatch):
    seen = {}
    monkeypatch.delenv("METEWRIGHT_URL", raising=False)
    monkeypatch.delenv("METEWRIGHT_TOKEN", raising=False)
    monkeypatch.setattr(cli, "_load_config",
                        lambda: {"metewrightUrl": "http://100.119.119.34:8780",
                                 "metewrightToken": "secret-tok"})
    monkeypatch.setattr(cli, "_load_user_config", lambda: {})
    with mock.patch.object(cli.urllib.request, "urlopen", _capture_urlopen(seen)):
        assert cli._metewright_api_quotas() == {"quotas": {"seats": []}}
    assert seen["url"] == "http://100.119.119.34:8780/v1/quotas"
    assert seen["auth"] == "Bearer secret-tok"


def test_api_quotas_none_on_connection_error():
    with mock.patch.object(cli.urllib.request, "urlopen", side_effect=OSError("refused")):
        assert cli._metewright_api_quotas() is None


def test_push_quota_fast_uses_api_only():
    sent = {}
    with mock.patch.dict("os.environ", {}, clear=False), \
            mock.patch.object(cli, "_metewright_api_quotas",
                              return_value={"quotas": {"seats": []}}), \
            mock.patch.object(cli, "_metewright_quotas",
                              side_effect=AssertionError("slow path must not run")), \
            mock.patch.object(cli, "_request",
                              lambda m, u, p, b: sent.update(path=p, body=b) or {}):
        assert cli.push_quota("me", "http://x") is True
    assert sent["path"] == "/api/agents/me/quota"
    assert sent["body"]["quota"]["schema"] == "partyline.quota.v1"


def test_push_quota_degrades_silently_without_metewright():
    with mock.patch.object(cli, "_metewright_api_quotas", return_value=None), \
            mock.patch.object(cli, "_request",
                              side_effect=AssertionError("must not push")):
        assert cli.push_quota("me", "http://x") is False


def test_push_quota_survives_push_failure():
    with mock.patch.object(cli, "_metewright_api_quotas",
                           return_value={"quotas": {"seats": []}}), \
            mock.patch.object(cli, "_request", side_effect=SystemExit("401")):
        assert cli.push_quota("me", "http://x") is False


def test_push_quota_env_opt_out():
    with mock.patch.dict("os.environ", {"PARTYLINE_NO_QUOTA": "1"}), \
            mock.patch.object(cli, "_metewright_api_quotas",
                              side_effect=AssertionError("opt-out must skip collect")):
        assert cli.push_quota("me", "http://x") is False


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
