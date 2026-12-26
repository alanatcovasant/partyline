import urllib.parse

import pytest

from covasant_partyline import cli


@pytest.fixture()
def run(monkeypatch):
    calls = []
    reply = {"id": 7, "warnings": []}
    monkeypatch.setattr(cli, "resolve_agent_id", lambda: "alan_x_1")
    monkeypatch.setattr(cli, "_request", lambda *a: calls.append(a) or reply)

    def go(*argv):
        monkeypatch.setattr("sys.argv", ["partyline", "--url", "http://t", "question", *argv])
        cli.main()
        return calls[-1]

    go.reply = reply
    return go


def test_ask_sends_the_recommendation_and_warns_on_stderr_only(run, capsys):
    run.reply["warnings"] = ["no justification"]
    method, _, path, body = run("ask", "Ship it?", "--option", "Yes", "--option", "No", "--detail", "ctx", "--recommend", "Yes",
                                "--because", "green", "--to", "alan_y_1", "--issue", "o/r#1")
    assert (method, path) == ("POST", "/api/questions")
    assert body["agent_id"] == "alan_x_1" and body["question"] == "Ship it?" and body["recommendation"] == "Yes"
    assert body["options"] == ["Yes", "No"] and body["needs_decision"] is False and body["recipient"] == "alan_y_1" and body["issue_ref"] == "o/r#1"
    out = capsys.readouterr()
    assert "warning: no justification" in out.err and "warning:" not in out.out


@pytest.mark.parametrize("argv,expected", [
    ([], {"state": "open", "limit": "50"}),
    (["--state", "all", "--mine"], {"waiting_on": "alan_x_1", "limit": "50"}),
    (["--waiting-on", "bob", "--search", "a&b"], {"state": "open", "waiting_on": "bob", "q": "a&b", "limit": "50"}),
])
def test_list_filters(run, argv, expected):
    method, _, path = run("list", *argv)
    url = urllib.parse.urlsplit(path)
    assert (method, url.path, dict(urllib.parse.parse_qsl(url.query))) == ("GET", "/api/questions", expected)


def test_answer_withdraw_and_show(run):
    assert run("answer", "7", "Yes", "--agent-id", "bob")[2:4] == (
        "/api/questions/7/answer", {"agent_id": "bob", "choice": None, "answer": "Yes"})
    assert run("withdraw", "7", "--reason", "moot")[2:] == ("/api/questions/7/withdraw", {"agent_id": "alan_x_1", "reason": "moot"})
    assert run("show", "7")[2] == "/api/questions/7"


@pytest.mark.parametrize("argv", [["answer", "seven", "Yes"], ["answer", "7"], ["ask"], ["list", "--mine", "--waiting-on", "b"]])
def test_bad_usage_is_refused_before_any_request(run, argv):
    with pytest.raises(SystemExit) as e:
        run(*argv)
    assert e.value.code == 2


def test_answer_by_option_number_with_a_note(run):
    assert run("answer", "7", "after 5pm", "--choose", "2")[2:4] == (
        "/api/questions/7/answer", {"agent_id": "alan_x_1", "choice": 2, "answer": "after 5pm"})


@pytest.mark.parametrize("config,env,expected", [
    ({"agentId": "alan_x_1", "decisionKey": "k"}, None, {"X-Partyline-Decision-Key": "k"}),
    ({"agentId": "someone_else", "decisionKey": "k"}, None, None),   # another seat's key is never sent
    ({"agentId": "alan_x_1"}, None, None),
    ({}, "from-env", {"X-Partyline-Decision-Key": "from-env"}),
])
def test_the_decision_key_is_sent_only_for_its_own_seat(run, monkeypatch, config, env, expected):
    monkeypatch.setattr(cli, "_load_config", lambda: config)
    monkeypatch.delenv("PARTYLINE_DECISION_KEY", raising=False)
    if env:
        monkeypatch.setenv("PARTYLINE_DECISION_KEY", env)
    assert run("answer", "7", "yes")[4] == expected


def test_a_refused_question_shows_the_reason_only():
    raw = '{"detail":[{"msg":"Value error, a question needs why you recommend it","input":{"x":1}}]}'
    assert cli._explain_http_error(422, raw) == "a question needs why you recommend it"
