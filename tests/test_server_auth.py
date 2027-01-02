"""Pluggable fail-closed server auth middleware (#117)."""
import pytest

from app import auth, server_auth
from app.config import ConfigInvalid


def test_invalid_or_incomplete_modes_fail_startup():
    with pytest.raises(ConfigInvalid):
        server_auth.resolve_auth_mode({"PARTYLINE_AUTH_MODE": "magic"})
    with pytest.raises(ConfigInvalid):
        server_auth.resolve_auth_mode({"PARTYLINE_AUTH_MODE": "bearer"})
    with pytest.raises(ConfigInvalid):
        server_auth.resolve_auth_mode({"PARTYLINE_AUTH_MODE": "none"})
    assert server_auth.resolve_auth_mode(
        {"PARTYLINE_AUTH_MODE": "none", "PARTYLINE_ALLOW_INSECURE_NO_AUTH": "1"}
    ) == "none"


def test_bearer_mode_enforces_tokens_and_exempts_health_and_webhook():
    env = {"PARTYLINE_AUTH_MODE": "bearer", "PARTYLINE_API_TOKENS": "secret_1, secret_2"}
    # Public paths exempted
    assert server_auth.check_request("/api/health", {}, env) is None
    assert server_auth.check_request("/api/webhooks/github", {}, env) is None
    # Protected paths refused without or with wrong token
    assert server_auth.check_request("/api/agents", {}, env).status_code == 401
    assert server_auth.check_request("/mcp", {"authorization": "Bearer wrong"}, env).status_code == 401
    # Valid tokens pass
    assert server_auth.check_request("/api/agents", {"authorization": "Bearer secret_1"}, env) is None
    assert server_auth.check_request("/mcp", {"authorization": "Bearer secret_2"}, env) is None


def test_trusted_proxy_mode_parses_iap_email_and_rejects_missing():
    env = {"PARTYLINE_AUTH_MODE": "trusted-proxy"}
    assert server_auth.check_request("/api/agents", {}, env).status_code == 401
    hdrs = {"x-goog-authenticated-user-email": "accounts.google.com:Alan@Covasant.COM"}
    assert server_auth.check_request("/api/agents", hdrs, env) is None
    assert server_auth.trusted_proxy_email(hdrs, env) == "alan@covasant.com"


def test_sign_in_ignores_spoofed_headers_without_trusted_proxy(monkeypatch):
    monkeypatch.delenv("PARTYLINE_AUTH_MODE", raising=False)
    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    assert auth.sign_in({"x-forwarded-email": "spoof@example.com"}).email is None
