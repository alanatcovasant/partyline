import pytest

from covasant_partyline import cli, person


@pytest.fixture()
def run(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_request", lambda *a: calls.append(a) or {})
    monkeypatch.delenv("PARTYLINE_DECISION_KEY", raising=False)

    def go(*argv):
        monkeypatch.setattr("sys.argv", ["partyline", "--url", "http://t", "person", *argv])
        cli.main()
        return calls[-1]

    return go


def test_show_link_and_unlink(run, monkeypatch):
    assert run("show")[0::2] == ("GET", "/api/people/me")
    assert run("link", "human_ann") == ("POST", "http://t", "/api/people/me/names", {"name": "human_ann"}, None)
    monkeypatch.setenv("PARTYLINE_DECISION_KEY", "k")
    assert run("unlink", "a&b") == ("DELETE", "http://t", "/api/people/me/names?name=a%26b", None,
                                    {"X-Partyline-Decision-Key": "k"})


def test_the_key_can_be_typed_but_never_given_as_an_argument(run, monkeypatch, capsys):
    monkeypatch.setattr(person.getpass, "getpass", lambda prompt: "typed")
    assert run("link", "x", "--ask-key")[4] == {"X-Partyline-Decision-Key": "typed"}
    assert "typed" not in capsys.readouterr().out
    with pytest.raises(SystemExit):
        run("link", "x", "--key", "k")
