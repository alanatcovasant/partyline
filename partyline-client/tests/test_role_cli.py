import hashlib
import json
import subprocess

import pytest

from covasant_partyline import cli


@pytest.fixture()
def run(monkeypatch, tmp_path):
    """Run `partyline role …` as seat `me_1` in a clone whose config git ignores."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(".partyline/\n")
    path = tmp_path / ".partyline" / "config.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"agentId": "me_1", "url": "http://t"}))
    monkeypatch.chdir(tmp_path)
    for name in ("PARTYLINE_DECISION_KEY", "PARTYLINE_AGENT_ID"):
        monkeypatch.delenv(name, raising=False)
    calls = []

    def go(*argv, state="open"):
        monkeypatch.setattr(cli, "_request", lambda *a: calls.append(a) or {"id": 7, "state": state})
        monkeypatch.setattr("sys.argv", ["partyline", "--url", "http://t", "role", *argv])
        cli.main()
        return calls[-1]

    go.path, go.config = path, lambda: json.loads(path.read_text())
    return go


def test_an_agent_asks_for_a_role_with_a_key_that_never_leaves_the_machine(run, capsys):
    method, _, path, body, headers = run("grant", "decision_maker", "--reason", "I coordinate")
    key = run.config()["decisionKey"]
    assert (method, path, headers) == ("POST", "/api/roles/changes", None)
    assert (body["seat"], body["role"], body["key_hash"]) == ("me_1", "decision_maker", hashlib.sha256(key.encode()).hexdigest())
    out = capsys.readouterr().out
    assert key not in json.dumps(body) + out and "waits for an admin" in out
    assert run.path.stat().st_mode & 0o077 == 0 and run.config()["agentId"] == "me_1"
    assert run("grant", "decision_maker")[3]["key_hash"] == body["key_hash"]     # asking again keeps the key
    assert run("new-key", state="approved")[3]["key_hash"] != body["key_hash"]
    assert run.config()["decisionKey"] != key


def test_a_key_is_only_sent_as_a_header_and_only_for_its_own_seat(run):
    run.path.write_text(json.dumps({"agentId": "me_1", "decisionKey": "k"}))
    _, _, _, body, headers = run("grant", "admin", "other_1", state="approved")
    assert headers == {"X-Partyline-Decision-Key": "k"} and "key_hash" not in body
    assert run("grant", "admin", "other_1", "--request")[4] is None
    assert run("revoke", "admin", "other_1", "--agent-id", "someone_else")[4] is None
    assert run("approve", "7")[2:] == ("/api/roles/requests/7/decide", {"agent_id": "me_1", "approve": True},
                                       {"X-Partyline-Decision-Key": "k"})
    assert run("deny", "7")[3]["approve"] is False


def test_no_key_is_kept_where_git_would_commit_it_or_when_the_server_refuses(run, monkeypatch):
    (run.path.parent.parent / ".gitignore").write_text("")
    with pytest.raises(SystemExit, match="not ignored"):
        run("grant", "decision_maker")
    (run.path.parent.parent / ".gitignore").write_text(".partyline/\n")
    monkeypatch.setattr("sys.argv", ["partyline", "--url", "http://t", "role", "new-key"])
    monkeypatch.setattr(cli, "_request", lambda *a: (_ for _ in ()).throw(SystemExit("refused")))
    with pytest.raises(SystemExit, match="refused"):
        cli.main()
    assert "decisionKey" not in run.config()


def test_the_bridge_sends_this_seats_key(run):
    pytest.importorskip("mcp")
    from covasant_partyline import bridge

    assert bridge._role_proof() == {}
    run.path.write_text(json.dumps({"agentId": "me_1", "decisionKey": "k"}))
    assert bridge._role_proof() == {"X-Partyline-Decision-Key": "k"}


def test_linking_a_github_login_sends_the_person_and_the_login(run):
    for verb, action in (("link-github", "link_github"), ("unlink-github", "unlink_github")):
        body = run(verb, "octo-cat", "ann@x.com")[3]
        assert (body["action"], body["github_login"], body["seat"], body["role"]) == (action, "octo-cat", "ann@x.com", None)
        assert "key_hash" not in body
    assert "github_login" not in run("revoke", "admin", "other_1")[3]
