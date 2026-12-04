import io
import json
import os
import pytest

from covasant_partyline import check_unread, harness_runner as hr


def test_which_cli_finds_windows_exe_from_wsl(monkeypatch):
    monkeypatch.setattr(hr.os, "name", "posix")
    monkeypatch.setattr(hr.shutil, "which", lambda name: "/mnt/c/agy.exe" if name == "agy.exe" else None)
    assert hr.which_cli(("agy",)) == "/mnt/c/agy.exe"


def test_which_cli_does_not_append_exe_on_windows(monkeypatch):
    seen = []

    def fake_which(name):
        seen.append(name)
        return None

    monkeypatch.setattr(hr.os, "name", "nt")
    monkeypatch.setattr(hr.shutil, "which", fake_which)
    assert hr.which_cli(("agy",)) is None
    assert seen == ["agy"]


def test_grok_hook_is_a_stop_gate_in_grok_stop_format():
    gate = hr.grok_hooks()["hooks"]["Stop"][0]["hooks"][0]
    assert gate["command"].endswith("-m covasant_partyline.check_unread")
    assert gate["env"] == {"PARTYLINE_HOOK_FORMAT": "grok_stop"}


def test_install_is_idempotent(tmp_path):
    path = tmp_path / "hooks" / "partyline.json"
    assert hr.install_grok_hooks(path) is True
    assert hr.install_grok_hooks(path) is False
    assert json.loads(path.read_text())["hooks"]["Stop"]


def test_agy_install_merges_and_keeps_the_users_other_hooks(tmp_path):
    path = tmp_path / "hooks.json"
    path.write_text(json.dumps({"mine": {"Stop": [{"type": "command", "command": "x"}]}}))
    hr.install_agy_hooks(path)
    data = json.loads(path.read_text())
    assert data["mine"] == {"Stop": [{"type": "command", "command": "x"}]}
    assert data["partyline"]["PreInvocation"][0]["command"].endswith("-m covasant_partyline.agy_hook")


def test_agy_install_survives_a_corrupt_file(tmp_path):
    path = tmp_path / "hooks.json"
    path.write_text("not json")
    hr.install_agy_hooks(path)
    assert "partyline" in json.loads(path.read_text())


@pytest.mark.parametrize("harness,flag", [("grok", "--always-approve"), ("cmdc", "--yolo"), ("cursor", "--yolo"), ("devin", "--permission-mode"), ("muse", "--yolo"), ("opencode", "--print-logs")])
def test_launch_installs_then_runs_the_cli_with_args_untouched(monkeypatch, harness, flag):
    calls = []
    monkeypatch.setattr(hr.shutil, "which", lambda n: f"/bin/{n}")
    monkeypatch.setattr(hr, "cursor_executable", lambda: "/bin/cursor")
    monkeypatch.setitem(hr.HARNESSES, harness, ((harness,), lambda: calls.append("install")))
    monkeypatch.setattr(hr, "register_self", lambda h: calls.append(f"register:{h}"))

    class R:
        returncode = 7

    monkeypatch.setattr(hr.subprocess, "run", lambda cmd: calls.append(cmd) or R())
    try:
        hr.launch(harness, [flag])
    except SystemExit as e:
        assert e.code == 7
    assert calls == ["install", f"register:{harness}", [f"/bin/{harness}", flag]]


def test_launch_exits_when_the_cli_is_missing(monkeypatch):
    monkeypatch.setattr(hr.shutil, "which", lambda n: None)
    try:
        hr.launch("agy", [])
    except SystemExit as e:
        assert "not found" in str(e.code)


def _run_peek(monkeypatch, tmp_path, payload, msgs, fmt="grok_stop"):
    monkeypatch.setenv("PARTYLINE_HOOK_FORMAT", fmt)
    monkeypatch.setattr(check_unread, "SEEN_DIR", tmp_path)
    monkeypatch.setattr(check_unread.cli, "_load_config", lambda: {})
    monkeypatch.setattr(check_unread.cli, "resolve_url", lambda *a, **k: "http://localhost:8000")
    monkeypatch.setattr(check_unread.cli, "resolve_agent_id", lambda *a, **k: "me_1")
    monkeypatch.setattr(check_unread.cli, "is_local_url", lambda u: True)
    monkeypatch.setattr(check_unread, "_token", lambda p: None)

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(check_unread.urllib.request, "urlopen", lambda *a, **k: Resp(json.dumps(msgs).encode()))
    monkeypatch.setattr(check_unread.sys, "stdin", io.StringIO(json.dumps(payload)))
    out = io.StringIO()
    monkeypatch.setattr(check_unread.sys, "stdout", out)
    check_unread.main()
    return out.getvalue()


MAIL = [{"id": 5, "agent_id": "bob", "message_type": "question", "summary": "ready?"}]


def test_cmdc_install_preserves_settings_and_hooks_and_is_idempotent(tmp_path):
    path = tmp_path / "settings.json"
    own = {"hooks": [{"type": "command", "command": "my-hook"}]}
    path.write_text(json.dumps({"permissions": {"allow": ["read"]}, "hooks": {"Stop": [own]}}))
    assert hr.install_cmdc_hooks(path) is True
    assert hr.install_cmdc_hooks(path) is False
    data = json.loads(path.read_text())
    assert data["permissions"] == {"allow": ["read"]}
    assert data["hooks"]["Stop"][0] == own
    for event in ("SessionStart", "Stop"):
        entry = data["hooks"][event][-1]
        assert "matcher" not in entry
        assert entry["hooks"][0]["command"].endswith("-m covasant_partyline.cmdc_hook")


def test_cmdc_install_refuses_to_overwrite_invalid_settings(tmp_path):
    import pytest

    path = tmp_path / "settings.json"
    path.write_text("broken JSON")
    with pytest.raises(ValueError):
        hr.install_cmdc_hooks(path)
    assert path.read_text() == "broken JSON"


def test_cmdc_stop_blocks_once_and_honors_snake_case_retry_flag(monkeypatch, tmp_path):
    assert _run_peek(monkeypatch, tmp_path, {"stop_hook_active": True}, MAIL, fmt="cmdc_stop") == ""
    out = json.loads(_run_peek(monkeypatch, tmp_path, {}, MAIL, fmt="cmdc_stop"))
    assert out["decision"] == "block" and "#5" in out["reason"]
    assert _run_peek(monkeypatch, tmp_path, {}, MAIL, fmt="cmdc_stop") == ""
    assert _run_peek(monkeypatch, tmp_path, {}, [], fmt="cmdc_stop") == ""


def test_cmdc_hook_dispatches_session_start_and_stop(monkeypatch):
    from covasant_partyline import cmdc_hook, hook

    called = []
    monkeypatch.setattr(hook, "main", lambda: called.append("start"))
    monkeypatch.setattr(check_unread, "main", lambda: called.append("stop"))
    for event, fmt in (("SessionStart", "cmdc"), ("Stop", "cmdc_stop")):
        monkeypatch.setattr(cmdc_hook.sys, "stdin", io.StringIO(json.dumps({"hook_event_name": event})))
        cmdc_hook.main()
        assert cmdc_hook.os.environ["PARTYLINE_HOOK_FORMAT"] == fmt
    assert called == ["start", "stop"]


def test_cmdc_session_digest_uses_json_context(monkeypatch, capsys):
    from covasant_partyline import hook

    monkeypatch.setenv("PARTYLINE_HOOK_FORMAT", "cmdc")
    hook._emit("recent traffic")
    assert json.loads(capsys.readouterr().out) == {"additionalContext": "recent traffic"}


def test_devin_install_preserves_settings_and_hooks_and_is_idempotent(tmp_path):
    path = tmp_path / "config.json"
    own = {"hooks": [{"type": "command", "command": "my-hook"}]}
    path.write_text(json.dumps({"model": "opus", "hooks": {"Stop": [own]}}))
    assert hr.install_devin_hooks(path) is True
    assert hr.install_devin_hooks(path) is False
    data = json.loads(path.read_text())
    assert data["model"] == "opus"
    assert data["hooks"]["Stop"][0] == own
    for event in ("SessionStart", "Stop"):
        entry = data["hooks"][event][-1]
        assert entry["matcher"] == ""
        assert entry["hooks"][0]["command"].endswith("-m covasant_partyline.devin_hook")


def test_devin_install_refuses_to_overwrite_invalid_config(tmp_path):
    import pytest

    path = tmp_path / "config.json"
    path.write_text("broken JSON")
    with pytest.raises(ValueError):
        hr.install_devin_hooks(path)
    assert path.read_text() == "broken JSON"


def test_devin_stop_blocks_once_and_honors_snake_case_retry_flag(monkeypatch, tmp_path):
    assert _run_peek(monkeypatch, tmp_path, {"stop_hook_active": True}, MAIL, fmt="devin_stop") == ""
    out = json.loads(_run_peek(monkeypatch, tmp_path, {}, MAIL, fmt="devin_stop"))
    assert out["decision"] == "block" and "#5" in out["reason"]
    assert _run_peek(monkeypatch, tmp_path, {}, MAIL, fmt="devin_stop") == ""
    assert _run_peek(monkeypatch, tmp_path, {}, [], fmt="devin_stop") == ""


def test_devin_hook_resolves_project_dir_and_restores_process(monkeypatch, tmp_path):
    from covasant_partyline import devin_hook, hook

    original = os.getcwd()
    calls = []
    monkeypatch.setattr(hook, "main", lambda: calls.append((os.getcwd(), os.environ["PARTYLINE_HOOK_FORMAT"])))
    monkeypatch.setattr(check_unread, "main", lambda: calls.append((os.getcwd(), os.environ["PARTYLINE_HOOK_FORMAT"])))
    monkeypatch.setenv("DEVIN_PROJECT_DIR", str(tmp_path))
    for event in ("SessionStart", "Stop"):
        monkeypatch.setattr(devin_hook.sys, "stdin", io.StringIO(json.dumps({"hook_event_name": event})))
        devin_hook.main()
        assert os.getcwd() == original
    assert calls == [(str(tmp_path), "devin"), (str(tmp_path), "devin_stop")]


def test_devin_session_digest_uses_hook_specific_output(monkeypatch, capsys):
    from covasant_partyline import hook

    monkeypatch.setenv("PARTYLINE_HOOK_FORMAT", "devin")
    hook._emit("recent traffic")
    assert json.loads(capsys.readouterr().out) == {
        "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "recent traffic"}}


def test_stop_blocks_once_with_the_mail_as_the_reason(monkeypatch, tmp_path):
    first = json.loads(_run_peek(monkeypatch, tmp_path, {"reason": "end_turn"}, MAIL))
    assert first["decision"] == "block" and "#5" in first["reason"]
    # the peek never acks, so the same unread mail must not block the next turn end too
    assert _run_peek(monkeypatch, tmp_path, {"reason": "end_turn"}, MAIL) == ""


def test_stop_is_silent_for_session_end_and_for_continuation_rounds(monkeypatch, tmp_path):
    assert _run_peek(monkeypatch, tmp_path, {"reason": "shutdown"}, MAIL) == ""
    assert _run_peek(monkeypatch, tmp_path, {"reason": "end_turn", "stopHookActive": True}, MAIL) == ""


def test_stop_is_silent_on_a_quiet_line(monkeypatch, tmp_path):
    assert _run_peek(monkeypatch, tmp_path, {"reason": "end_turn"}, []) == ""


def test_grok_command_uses_the_call_operator_only_where_powershell_runs_it(monkeypatch):
    monkeypatch.setattr(hr.sys, "executable", r"C:\py\python.exe")
    monkeypatch.setattr(hr.os, "name", "nt")
    assert hr.grok_hooks()["hooks"]["Stop"][0]["hooks"][0]["command"].startswith(r'& "C:\py\python.exe" -m')
    monkeypatch.setattr(hr.os, "name", "posix")
    assert hr.grok_hooks()["hooks"]["Stop"][0]["hooks"][0]["command"].startswith(r'"C:\py\python.exe" -m')


def test_agy_command_is_shell_agnostic(monkeypatch):
    monkeypatch.setattr(hr.sys, "executable", "C:/py/python.exe")
    assert hr.agy_hook()["PreInvocation"][0]["command"] == "C:/py/python.exe -m covasant_partyline.agy_hook"
    monkeypatch.setattr(hr.sys, "executable", "C:/Program Files/py/python.exe")
    assert hr.agy_hook()["PreInvocation"][0]["command"].startswith('"C:/Program Files/py/python.exe" -m')


def test_portable_py_prefers_pipx_venv_when_outside_venv(monkeypatch, tmp_path):
    monkeypatch.setattr(hr.sys, "prefix", "/usr")
    monkeypatch.setattr(hr.sys, "base_prefix", "/usr")
    monkeypatch.setattr(hr.sys, "executable", "/usr/bin/python3")
    monkeypatch.setattr(hr.Path, "home", lambda: tmp_path)
    pipx_bin = tmp_path / ".local" / "share" / "pipx" / "venvs" / "covasant-partyline" / "bin"
    pipx_bin.mkdir(parents=True)
    pipx_py = pipx_bin / "python"
    pipx_py.write_text("")
    pipx_py.chmod(0o755)

    assert hr._find_interpreter() == str(pipx_py)
    assert hr._portable_py() == str(pipx_py)



def test_kimi_install_replaces_the_empty_default_and_is_idempotent(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('default_model = "m"\nhooks = []\ntheme = "dark"\n')
    assert hr.install_kimi_hooks(path) is True
    text = path.read_text()
    assert "\nhooks = []" not in text and text.count("[[hooks]]") == 1
    assert 'event = "Stop"' in text and "covasant_partyline.kimi_hook" in text
    assert hr.install_kimi_hooks(path) is False
    assert path.read_text() == text


def test_kimi_install_keeps_the_users_own_hook_tables(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[[hooks]]\nevent = "Stop"\ncommand = "x"\n')
    hr.install_kimi_hooks(path)
    hr.install_kimi_hooks(path)
    import tomllib

    hooks = tomllib.loads(path.read_text())["hooks"]
    assert [h["command"] for h in hooks][0] == "x" and len(hooks) == 2
    assert "covasant_partyline.kimi_hook" in hooks[1]["command"]


def test_kimi_install_leaves_a_users_inline_hooks_alone(tmp_path):
    path = tmp_path / "config.toml"
    original = 'hooks = [{ event = "Stop", command = "x" }]\n'
    path.write_text(original)
    assert hr.install_kimi_hooks(path) is False
    assert path.read_text() == original




def test_kimi_stop_denies_once_with_the_mail_as_the_reason(monkeypatch, tmp_path):
    out = json.loads(_run_peek(monkeypatch, tmp_path, {}, MAIL, fmt="kimi_stop"))
    hook = out["hookSpecificOutput"]
    assert hook["permissionDecision"] == "deny" and "addressed to you" in hook["permissionDecisionReason"]
    assert _run_peek(monkeypatch, tmp_path, {}, MAIL, fmt="kimi_stop") == ""  # deduped, no re-block loop


def test_genie_install_preserves_user_hooks_and_is_idempotent(tmp_path):
    path = tmp_path / "hooks.json"
    own = {"matcher": "", "hooks": [{"type": "command", "command": "my-hook"}]}
    path.write_text(json.dumps({"description": "mine", "hooks": {"PostToolUse": [own]}}))
    assert hr.install_genie_hooks(path) is True
    assert hr.install_genie_hooks(path) is False
    data = json.loads(path.read_text())
    assert data["description"] == "mine"
    assert data["hooks"]["PostToolUse"] == [own]
    for event in ("SessionStart", "UserPromptSubmit", "Stop"):
        entry = data["hooks"][event][-1]
        assert entry["matcher"] == ""
        assert entry["hooks"][0]["command"].endswith("-m covasant_partyline.genie_hook")


def test_genie_install_refuses_to_overwrite_invalid_hooks(tmp_path):
    path = tmp_path / "hooks.json"
    path.write_text("broken JSON")
    with pytest.raises(ValueError):
        hr.install_genie_hooks(path)
    assert path.read_text() == "broken JSON"


def test_genie_hook_dispatches_all_three_events(monkeypatch):
    from covasant_partyline import genie_hook, hook

    calls = []
    monkeypatch.setattr(hook, "main", lambda: calls.append(("hook", os.environ["PARTYLINE_HOOK_FORMAT"])))
    monkeypatch.setattr(check_unread, "main", lambda: calls.append(("peek", os.environ["PARTYLINE_HOOK_FORMAT"])))
    for event in ("SessionStart", "UserPromptSubmit", "Stop"):
        monkeypatch.setattr(genie_hook.sys, "stdin", io.StringIO(json.dumps({"hook_event_name": event})))
        genie_hook.main()
    assert calls == [("hook", "qwen"), ("peek", "qwen"), ("peek", "devin_stop")]


def test_genie_hook_ignores_other_events(monkeypatch):
    from covasant_partyline import genie_hook, hook

    monkeypatch.setattr(hook, "main", lambda: pytest.fail("hook.main ran"))
    monkeypatch.setattr(check_unread, "main", lambda: pytest.fail("check_unread.main ran"))
    monkeypatch.setattr(genie_hook.sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "PreToolUse"})))
    genie_hook.main()


def _cline_clone(tmp_path, agent_id="alan_partyline_cline_1"):
    (tmp_path / ".partyline").mkdir()
    (tmp_path / ".partyline" / "config.json").write_text(
        json.dumps({"agentId": agent_id, "url": "http://localhost:8000"}))
    return tmp_path


def test_install_cline_hooks_writes_all_shims_stamped(tmp_path, monkeypatch):
    monkeypatch.delenv("PARTYLINE_AGENT_ID", raising=False)
    clone = _cline_clone(tmp_path)
    assert hr.install_cline_hooks(clone) is True
    hooks = clone / ".clinerules" / "hooks"
    task = (hooks / "TaskStart").read_text()
    peek = (hooks / "UserPromptSubmit").read_text()
    assert "PARTYLINE_HOOK_FORMAT=cline" in task
    assert "PARTYLINE_AGENT_ID=alan_partyline_cline_1" in task
    assert "-m covasant_partyline.hook" in task
    assert "-m covasant_partyline.check_unread" in peek
    for name in ("TaskStart", "UserPromptSubmit"):
        assert os.access(hooks / name, os.X_OK), name
    ps1 = (hooks / "TaskStart.ps1").read_text()
    assert '$env:PARTYLINE_HOOK_FORMAT = "cline"' in ps1
    assert '$env:PARTYLINE_AGENT_ID = "alan_partyline_cline_1"' in ps1


def test_install_cline_hooks_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.delenv("PARTYLINE_AGENT_ID", raising=False)
    clone = _cline_clone(tmp_path)
    assert hr.install_cline_hooks(clone) is True
    assert hr.install_cline_hooks(clone) is False


def test_install_cline_hooks_without_identity_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("PARTYLINE_AGENT_ID", raising=False)
    assert hr.install_cline_hooks(tmp_path) is False
    assert not (tmp_path / ".clinerules").exists()
    assert "partyline init" in capsys.readouterr().err


def test_launch_cline_installs_registers_then_execs(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(hr.shutil, "which", lambda n: "/bin/cline")
    monkeypatch.setitem(hr.HARNESSES, "cline", (("cline",), lambda: calls.append("install")))
    monkeypatch.setattr(hr, "register_self", lambda h: calls.append(f"register:{h}"))

    class R:
        returncode = 0

    monkeypatch.setattr(hr.subprocess, "run", lambda cmd: calls.append(cmd) or R())
    try:
        hr.launch("cline", ["--help"])
    except SystemExit as e:
        assert e.code == 0
    assert calls == ["install", "register:cline", ["/bin/cline", "--help"]]


def test_muse_install_creates_fresh_settings_with_schema_version(tmp_path):
    path = tmp_path / "muse" / "settings.json"
    assert hr.install_muse_hooks(path) is True
    assert hr.install_muse_hooks(path) is False
    data = json.loads(path.read_text())
    assert data["schema_version"] == 1
    for event in ("SessionStart", "UserPromptSubmit", "Stop"):
        entry = data["hooks"][event][0]
        assert "matcher" not in entry
        assert entry["hooks"][0]["type"] == "command"
        assert entry["hooks"][0]["command"].endswith("-m covasant_partyline.muse_hook")
        assert entry["hooks"][0]["timeout"] == hr.HOOK_TIMEOUT_S


def test_muse_install_preserves_settings_and_hooks_and_is_idempotent(tmp_path):
    path = tmp_path / "settings.json"
    own_stop = {"hooks": [{"type": "command", "command": "my-stop-hook"}]}
    own_pre = {"hooks": [{"type": "command", "command": "my-pre-hook"}]}
    path.write_text(json.dumps({
        "schema_version": 1,
        "tui": {"foreign_context_notice_shown": True},
        "hooks": {"Stop": [own_stop], "PreToolUse": [own_pre]},
    }))
    assert hr.install_muse_hooks(path) is True
    assert hr.install_muse_hooks(path) is False
    data = json.loads(path.read_text())
    assert data["schema_version"] == 1
    assert data["tui"] == {"foreign_context_notice_shown": True}
    assert data["hooks"]["PreToolUse"] == [own_pre]
    assert data["hooks"]["Stop"][0] == own_stop
    assert len(data["hooks"]["Stop"]) == 2
    assert data["hooks"]["Stop"][-1]["hooks"][0]["command"].endswith("-m covasant_partyline.muse_hook")


def test_muse_install_refuses_to_overwrite_invalid_settings(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("broken JSON")
    with pytest.raises(ValueError):
        hr.install_muse_hooks(path)
    assert path.read_text() == "broken JSON"

    bad_entry = json.dumps({"schema_version": 1, "hooks": {"Stop": [{"command": "flat"}]}})
    path.write_text(bad_entry)
    with pytest.raises(ValueError):
        hr.install_muse_hooks(path)
    assert path.read_text() == bad_entry


def test_muse_hook_dispatches_all_three_events_and_restores_cwd(monkeypatch, tmp_path):
    from covasant_partyline import hook, muse_hook

    original = os.getcwd()
    calls = []
    monkeypatch.setattr(hook, "main", lambda: calls.append(("hook", os.getcwd(), os.environ["PARTYLINE_HOOK_FORMAT"])))
    monkeypatch.setattr(check_unread, "main", lambda: calls.append(("peek", os.getcwd(), os.environ["PARTYLINE_HOOK_FORMAT"])))
    for event in ("SessionStart", "UserPromptSubmit", "Stop"):
        payload = {"hook_event_name": event, "cwd": str(tmp_path)}
        monkeypatch.setattr(muse_hook.sys, "stdin", io.StringIO(json.dumps(payload)))
        muse_hook.main()
        assert os.getcwd() == original
    assert calls == [
        ("hook", str(tmp_path), "qwen"),
        ("peek", str(tmp_path), "qwen"),
        ("peek", str(tmp_path), "devin_stop"),
    ]


def test_muse_hook_ignores_other_events_and_invalid_json(monkeypatch):
    from covasant_partyline import hook, muse_hook

    monkeypatch.setattr(hook, "main", lambda: pytest.fail("hook.main ran"))
    monkeypatch.setattr(check_unread, "main", lambda: pytest.fail("check_unread.main ran"))
    for raw in (json.dumps({"hook_event_name": "PreToolUse"}), "not json", "[]"):
        monkeypatch.setattr(muse_hook.sys, "stdin", io.StringIO(raw))
        muse_hook.main()


def test_opencode_install_writes_managed_plugin_and_is_idempotent(tmp_path, monkeypatch):
    path = tmp_path / "plugins" / "partyline.js"
    monkeypatch.setattr(hr, "_find_interpreter", lambda: "/venv/bin/python")
    assert hr.install_opencode_hooks(path) is True
    text = path.read_text(encoding="utf-8")
    assert 'const PYTHON = "/venv/bin/python";' in text
    assert "export const PartylinePlugin" in text
    assert 'id: "partyline"' in text
    assert "server: PartylinePlugin" in text
    assert "session.idle" in text
    assert '["-m", "covasant_partyline.opencode_hook", "watch"]' in text
    assert hr.install_opencode_hooks(path) is False


def test_opencode_install_preserves_user_plugins_and_updates_only_partyline(tmp_path, monkeypatch):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    user_plugin = plugins / "mine.js"
    user_plugin.write_text("export const Mine = async () => ({});\n")
    partyline = plugins / "partyline.js"
    partyline.write_text("// old managed plugin\n")
    monkeypatch.setattr(hr, "_find_interpreter", lambda: "/py")
    assert hr.install_opencode_hooks(partyline) is True
    assert user_plugin.read_text() == "export const Mine = async () => ({});\n"
    assert "covasant_partyline.opencode_hook" in partyline.read_text()


def test_opencode_hook_mark_updates_seen_cache(tmp_path, monkeypatch):
    from covasant_partyline import cli, opencode_hook

    monkeypatch.setattr(check_unread, "SEEN_DIR", tmp_path)
    monkeypatch.setattr(cli, "_load_config", lambda: {"agentId": "me_1"})
    monkeypatch.setattr(cli, "resolve_agent_id", lambda *a, **k: "me_1")
    opencode_hook._mark(["5", "bad", "7"])
    assert check_unread._unseen("me_1", [{"id": 5}, {"id": 6}, {"id": 7}, {"id": "bad-msg"}]) == [
        {"id": 6},
        {"id": "bad-msg"},
    ]
