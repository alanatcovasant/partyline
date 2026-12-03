"""Cross-process token cache: one `databricks auth token` mint serves many CLI processes."""
import base64
import json
import subprocess
import time

import pytest

from covasant_partyline import cli


def _jwt(exp: float) -> str:
    def seg(obj) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{seg({'alg': 'none'})}.{seg({'exp': exp})}.sig"


@pytest.fixture()
def cache_file(tmp_path, monkeypatch):
    path = tmp_path / "token-cache.json"
    monkeypatch.setattr(cli, "TOKEN_CACHE_FILE", path)
    return path


def _fake_run_factory(calls, token):
    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"access_token": token}), "")
    return fake_run


def test_mint_reuses_cached_token_without_subprocess(cache_file, monkeypatch):
    token = _jwt(time.time() + 3600)
    cache_file.write_text(json.dumps({"dev-eastus2": {"token": token, "exp": time.time() + 3600}}))
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: pytest.fail("subprocess must not run on a cache hit"))
    assert cli._mint_token("dev-eastus2") == token


def test_mint_caches_the_token_it_mints(cache_file, monkeypatch):
    token = _jwt(time.time() + 3600)
    calls = []
    monkeypatch.setattr(cli.subprocess, "run", _fake_run_factory(calls, token))
    assert cli._mint_token("dev-eastus2") == token
    assert len(calls) == 1
    # A "second process" (fresh call) is served from the file, not the CLI.
    assert cli._cached_token("dev-eastus2") == token
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: pytest.fail("subprocess must not run"))
    assert cli._mint_token("dev-eastus2") == token


def test_expired_or_inside_margin_cache_is_not_reused(cache_file, monkeypatch):
    fresh = _jwt(time.time() + 3600)
    calls = []
    monkeypatch.setattr(cli.subprocess, "run", _fake_run_factory(calls, fresh))
    for exp in (time.time() - 10, time.time() + 30):  # expired, then inside the 120s margin
        cache_file.write_text(json.dumps({"dev-eastus2": {"token": _jwt(exp), "exp": exp}}))
        assert cli._mint_token("dev-eastus2") == fresh
    assert len(calls) == 2


def test_cache_is_keyed_by_profile_and_failures_are_not_cached(cache_file, monkeypatch):
    token = _jwt(time.time() + 3600)
    cache_file.write_text(json.dumps({"other": {"token": token, "exp": time.time() + 3600}}))
    assert cli._cached_token("dev-eastus2") is None
    assert cli._cached_token("other") == token
    monkeypatch.setattr(cli, "_mint_warned", False)
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("no databricks")))
    assert cli._mint_token("dev-eastus2") is None
    stored = json.loads(cache_file.read_text())
    assert "dev-eastus2" not in stored  # a failed mint never poisons the cache


def test_corrupt_cache_file_is_ignored(cache_file, monkeypatch):
    cache_file.write_text("not json {")
    token = _jwt(time.time() + 3600)
    calls = []
    monkeypatch.setattr(cli.subprocess, "run", _fake_run_factory(calls, token))
    assert cli._mint_token("dev-eastus2") == token and len(calls) == 1
