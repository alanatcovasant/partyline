"""Tests for provider-agnostic client auth resolver (#118)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from covasant_partyline import auth_provider


def test_resolve_provider():
    assert auth_provider.resolve_provider(url="http://localhost:8000", env={}) == "none"
    assert auth_provider.resolve_provider(url="https://example.test", env={"PARTYLINE_AUTH_PROVIDER": "bearer"}) == "bearer"
    assert auth_provider.resolve_provider(url="https://example.test", cfg={"authProvider": "command"}, env={}) == "command"
    with pytest.raises(ValueError):
        auth_provider.resolve_provider(env={"PARTYLINE_AUTH_PROVIDER": "bogus"})


def test_bearer_and_command_tokens():
    assert auth_provider.resolve_token("none", env={"PARTYLINE_TOKEN": "abc"}) is None
    assert auth_provider.resolve_token("bearer", env={"PARTYLINE_TOKEN": "tok_123"}) == "tok_123"
    assert auth_provider.resolve_token("static", env={"PARTYLINE_BEARER_TOKEN": "tok_456"}) == "tok_456"
    tok = auth_provider.resolve_token(
        "command",
        env={"PARTYLINE_AUTH_COMMAND": f'{sys.executable} -c "print(\'raw_tok\')"'},
    )
    assert tok == "raw_tok"
    jtok = auth_provider.resolve_token(
        "command",
        env={"PARTYLINE_AUTH_COMMAND": f'{sys.executable} -c \'import json; print(json.dumps({{"id_token": "jwt_1"}}))\''},
    )
    assert jtok == "jwt_1"
