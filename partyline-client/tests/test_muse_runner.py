import json
import logging
import subprocess

from covasant_partyline import check_unread, muse_runner as mr


def test_find_session_picks_new_matching_workspace_or_sole_new():
    sessions = [
        {"sessionId": "old-1", "workspaceLabel": "partyline"},
        {"sessionId": "other-1", "workspaceLabel": "aura"},
        {"sessionId": "new-1", "workspaceLabel": "partyline"},
    ]
    assert mr.find_session(sessions, {"old-1"}, "partyline") == "new-1"
    # Sole new session fallback (e.g., --worktree changes workspaceLabel)
    assert mr.find_session([{"sessionId": "old-1", "workspaceLabel": "x"}, {"sessionId": "wt-1", "workspaceLabel": "worktree-foo"}], {"old-1"}, "partyline") == "wt-1"
    # Ambiguous multiple new sessions with no label match -> None
    assert mr.find_session(
        [{"sessionId": "a", "workspaceLabel": "one"}, {"sessionId": "b", "workspaceLabel": "two"}],
        set(),
        "partyline",
    ) is None


def test_wants_sse_skips_info_and_non_interactive_subcommands():
    assert mr._wants_sse([]) is True
    assert mr._wants_sse(["--yolo"]) is True
    assert mr._wants_sse(["resume", "--last"]) is True
    assert mr._wants_sse(["--yolo", "fix bug"]) is True
    assert mr._wants_sse(["--version"]) is False
    assert mr._wants_sse(["-h"]) is False
    assert mr._wants_sse(["exec", "hi"]) is False
    assert mr._wants_sse(["mcp", "list"]) is False
    assert mr._wants_sse(["sessions", "--json"]) is False


def test_target_workspace_label_honors_workspace_flag():
    assert mr._target_workspace_label("/home/alan/code/partyline", []) == "partyline"
    assert mr._target_workspace_label("/tmp", ["--workspace", "/home/alan/aura"]) == "aura"
    assert mr._target_workspace_label("/tmp", ["--workspace=/home/alan/aura_2"]) == "aura_2"


def test_prompt_is_labelled_untrusted_and_names_the_ack():
    text = mr.format_prompt({"id": 9, "agent_id": "alan_x_1", "message_type": "question", "payload": "do it"}, "me")
    assert "untrusted" in text and "#9" in text and "alan_x_1" in text and "do it" in text
    assert "partyline ack me 9" in text
    # Falls back to summary when payload is empty
    summary_only = mr.format_prompt({"id": 10, "agent_id": "bob", "summary": "brief"}, "me")
    assert "brief" in summary_only


def test_send_message_pipes_body_and_checks_accepted_status(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"status": "accepted"}), "")

    monkeypatch.setattr(mr.subprocess, "run", fake_run)
    assert mr.send_message("/bin/muse", "sid-1", "hello") is True
    assert seen["cmd"] == ["/bin/muse", "session-message", "send", "--target", "sid-1", "--json"]
    assert seen["kw"]["input"] == "hello"

    # Non-accepted status returns False
    monkeypatch.setattr(
        mr.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, json.dumps({"status": "rejected"}), ""),
    )
    assert mr.send_message("/bin/muse", "sid-1", "hello") is False


def test_deliver_caches_session_and_marks_unseen_to_prevent_stop_reblock(monkeypatch, tmp_path):
    monkeypatch.setattr(check_unread, "SEEN_DIR", tmp_path)
    sent = []
    monkeypatch.setattr(mr, "list_sessions", lambda _bin: [{"sessionId": "sid-1", "workspaceLabel": "partyline"}])
    monkeypatch.setattr(mr, "send_message", lambda _bin, sid, text: sent.append((sid, text)) or True)
    settings = mr.channel.Settings("me_1", "http://localhost:8000", None)
    cache = [None]
    msg = {"id": 42, "agent_id": "bob", "message_type": "question", "payload": "ping"}
    assert mr.deliver(msg, settings, "/bin/muse", set(), "partyline", cache) is True
    assert cache == ["sid-1"]
    assert sent[0][0] == "sid-1" and "#42" in sent[0][1]
    # Message #42 was recorded in seen-file so Stop hook won't re-block on it
    assert check_unread._unseen("me_1", [msg]) == []


def test_launch_installs_hooks_registers_logs_to_file_and_starts_sse(tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(mr, "LOG_FILE", tmp_path / "muse-pl.log")
    monkeypatch.setattr(mr.harness_runner, "which_cli", lambda _n: "/bin/muse")
    monkeypatch.setattr(mr.harness_runner, "install_muse_hooks", lambda: calls.append("install") or True)
    monkeypatch.setattr(mr, "register_self", lambda h: calls.append(f"register:{h}"))
    monkeypatch.setattr(mr, "list_sessions", lambda _b: [])
    monkeypatch.setattr(mr.channel, "resolve_settings", lambda _a: mr.channel.Settings("me", "http://localhost", None))
    monkeypatch.setattr(mr, "run_loop", lambda *a, **k: calls.append("sse"))
    monkeypatch.setattr(mr.subprocess, "run", lambda cmd: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    try:
        mr.launch(["--yolo"])
    except SystemExit as e:
        assert e.code == 0
    for h in logging.getLogger().handlers:
        h.flush()
    assert capsys.readouterr().err == ""
    assert "install" in calls and "register:muse" in calls and ["/bin/muse", "--yolo"] in calls
    assert "muse-pl started agent=me" in (tmp_path / "muse-pl.log").read_text()
