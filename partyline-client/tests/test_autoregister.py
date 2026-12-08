import pytest

from covasant_partyline import autoregister as ar


@pytest.fixture
def posts(monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(ar.cli, "_request", lambda method, url, path, body=None: sent.append((method, url, path, body)))
    monkeypatch.setattr(ar.cli, "_mint_token", lambda p: None)
    monkeypatch.setattr(ar.cli, "_load_user_config", lambda: {"owner": "alan"})
    monkeypatch.setattr(ar, "_git", lambda *a: str(tmp_path) if a[0] == "rev-parse" and "--show-toplevel" in a else "develop")
    monkeypatch.delenv("PARTYLINE_AGENT_ID", raising=False)
    monkeypatch.delenv("PARTYLINE_URL", raising=False)
    return sent


def test_registers_the_configured_agent_with_harness_and_workdir(monkeypatch, posts, tmp_path):
    monkeypatch.setattr(ar.cli, "_load_config", lambda: {"agentId": "alan_repo_1", "url": "http://localhost:8000"})
    assert ar.register_self("grok") == "alan_repo_1"
    (method, url, path, body), = posts
    assert (method, url, path) == ("POST", "http://localhost:8000", "/api/agents")
    assert body["agent_id"] == "alan_repo_1" and body["harness"] == "grok"
    assert body["owner"] == "alan" and body["repo"] == tmp_path.name and body["branch"] == "develop"
    assert body["workdirs"]


def test_uses_config_repo_over_directory_name(monkeypatch, posts, tmp_path):
    # The queue is keyed on the GitHub slug; a config "repo" must win over the clone
    # dir name (auraa_2, wt-*) or the seat silently searches a queue that does not exist.
    monkeypatch.setattr(ar.cli, "_load_config",
                        lambda: {"agentId": "alan_aura_2", "url": "http://localhost:8000",
                                 "repo": "covasant/Aura"})
    assert ar.register_self("codex") == "alan_aura_2"
    assert posts[0][3]["repo"] == "covasant/Aura"


def test_does_nothing_without_a_configured_identity(monkeypatch, posts):
    monkeypatch.setattr(ar.cli, "_load_config", lambda: {})
    assert ar.register_self("agy") is None
    assert posts == []


def test_an_unreachable_line_does_not_stop_the_launch(monkeypatch, posts):
    monkeypatch.setattr(ar.cli, "_load_config", lambda: {"agentId": "alan_repo_1", "url": "http://localhost:8000"})

    def boom(*a, **k):
        raise SystemExit("Connection failed")

    monkeypatch.setattr(ar.cli, "_request", boom)
    assert ar.register_self("codex") is None


def test_registration_carries_configured_human_identity(monkeypatch, posts, tmp_path):
    monkeypatch.setattr(ar.cli, "_load_config", lambda: {
        "agentId": "alan_repo_1", "url": "http://localhost:8000", "owner": "alanatcovasant",
        "ownerEmail": "alan@example.com", "ownerDisplayName": "Alan", "ownerAliases": ["alan"],
    })
    monkeypatch.setattr(ar.cli, "_load_user_config", lambda: {})
    assert ar.register_self("devin") == "alan_repo_1"
    body = posts[0][3]
    assert body["owner"] == "alanatcovasant"
    assert body["owner_email"] == "alan@example.com"
    assert body["owner_display_name"] == "Alan"
    assert body["owner_aliases"] == ["alan"]
