"""CLI ergonomics for the agent work-status indicator (#121)."""

import json
import urllib.parse

import pytest

from covasant_partyline import cli


def _run(argv):
    args = cli.build_parser().parse_args(argv)
    args.func(args)
    return args


def test_status_command_auto_resolves_agent_from_clone_config(monkeypatch, tmp_path):
    clone = tmp_path / "clone"
    (clone / ".partyline").mkdir(parents=True)
    (clone / ".partyline" / "config.json").write_text(
        json.dumps({"agentId": "alan_partyline_devin_1", "url": "http://localhost:8000"}),
        encoding="utf-8",
    )
    monkeypatch.chdir(clone)
    monkeypatch.delenv("PARTYLINE_AGENT_ID", raising=False)
    captured = []
    monkeypatch.setattr(cli, "_request", lambda *args: captured.append(args) or {})

    _run([
        "status", "busy", "implementing #116",
        "--issue", "alanatcovasant/partyline#116",
    ])

    method, _url, path, body = captured[0]
    assert method == "PATCH"
    assert path == "/api/agents/alan_partyline_devin_1/status"
    assert body == {
        "work_status": "busy",
        "note": "implementing #116",
        "issue_ref": "alanatcovasant/partyline#116",
    }


def test_status_command_explicit_agent_flag_wins(monkeypatch):
    monkeypatch.setenv("PARTYLINE_AGENT_ID", "env_agent")
    captured = []
    monkeypatch.setattr(cli, "_request", lambda *args: captured.append(args) or {})

    _run(["status", "blocked", "need GCP project", "--agent", "flag_agent"])

    method, _url, path, body = captured[0]
    assert method == "PATCH"
    assert path == "/api/agents/flag_agent/status"
    assert body["work_status"] == "blocked"
    assert body["note"] == "need GCP project"


def test_bare_status_prints_current_agent_row(monkeypatch, capsys):
    monkeypatch.setenv("PARTYLINE_AGENT_ID", "alan_partyline_devin_1")
    rows = [{
        "agent_id": "alan_partyline_devin_1",
        "status": "live",
        "work_status": "available",
        "work_status_note": "ready for next item",
    }]
    captured = []

    def fake_request(method, url, path, body=None):
        captured.append((method, path, body))
        return rows

    monkeypatch.setattr(cli, "_request", fake_request)
    _run(["status"])

    assert captured == [("GET", "/api/agents?include_stale=true", None)]
    out = json.loads(capsys.readouterr().out)
    assert out["agent_id"] == "alan_partyline_devin_1"
    assert out["status"] == "live"
    assert out["work_status"] == "available"


def test_status_command_requires_an_identity(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PARTYLINE_AGENT_ID", raising=False)
    monkeypatch.setattr(cli, "_load_config", lambda: {})
    with pytest.raises(SystemExit, match="no agent identity"):
        _run(["status", "available"])


def test_status_command_rejects_invalid_state_before_any_request(monkeypatch):
    monkeypatch.setattr(cli, "_request", lambda *args: pytest.fail("unexpected network call"))
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["status", "free"])


def test_agents_filters_encode_status_repo_owner_and_reading(monkeypatch):
    captured = []
    monkeypatch.setattr(cli, "_request", lambda *args: captured.append(args) or [])

    _run([
        "agents", "--available", "--repo", "alanatcovasant/partyline",
        "--owner", "alan", "--reading",
    ])

    method, _url, path = captured[0][:3]
    assert method == "GET"
    endpoint, query = path.split("?", 1)
    assert endpoint == "/api/agents"
    assert urllib.parse.parse_qs(query) == {
        "work_status": ["available"],
        "repo": ["alanatcovasant/partyline"],
        "owner": ["alan"],
        "only_reading": ["true"],
    }


def test_agents_status_list_shorthands_dedupe_and_all_opt_in(monkeypatch):
    captured = []
    monkeypatch.setattr(cli, "_request", lambda *args: captured.append(args) or [])

    _run(["agents", "--status", "busy,blocked", "--blocked", "--all"])

    path = captured[0][2]
    query = urllib.parse.parse_qs(path.split("?", 1)[1])
    assert query["work_status"] == ["busy,blocked"]
    assert query["include_stale"] == ["true"]


def test_agents_rejects_conflicting_status_shorthand_is_impossible_by_design(monkeypatch):
    # Shorthands union rather than conflict: `--available --blocked` means either state,
    # matching the REST comma-list contract.
    captured = []
    monkeypatch.setattr(cli, "_request", lambda *args: captured.append(args) or [])
    _run(["agents", "--available", "--blocked"])
    query = urllib.parse.parse_qs(captured[0][2].split("?", 1)[1])
    assert query["work_status"] == ["available,blocked"]


def test_progress_done_keep_status_is_forwarded(monkeypatch, tmp_path):
    folder = tmp_path / "Partyline"
    folder.mkdir()
    monkeypatch.chdir(folder)
    monkeypatch.setattr(cli, "resolve_agent_id", lambda: "alan_partyline_devin_1")
    captured = []
    monkeypatch.setattr(cli, "_request", lambda *args: captured.append(args) or {})

    _run(["progress", "done", "complete", "--keep-status"])

    body = captured[0][3]
    assert body["status"] == "done"
    assert body["keep_status"] is True


def test_work_release_keep_status_is_forwarded(monkeypatch):
    captured = []
    monkeypatch.setattr(cli, "_request", lambda *args: captured.append(args) or {"released": True})
    monkeypatch.delenv("PARTYLINE_GH_CLAIM", raising=False)

    _run([
        "work", "release", "--issue", "alanatcovasant/partyline#121",
        "--agent-id", "alan_partyline_devin_1", "--keep-status",
    ])

    body = captured[0][3]
    assert body["issue_ref"] == "alanatcovasant/partyline#121"
    assert body["keep_status"] is True
