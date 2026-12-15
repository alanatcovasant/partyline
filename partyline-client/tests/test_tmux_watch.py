"""partyline#84 — tmux-watch: idle panes with addressed mail get nudged, never busy/dead/shell panes."""

import urllib.error

from covasant_partyline import tmux_watch


def pane(name, path="/clone", command="devin", dead="0", in_mode="0", index=None):
    # index defaults to name so busy/nudge assertions stay readable; real panes
    # carry the tmux window_index, which is the -t target (names can repeat).
    return {
        "index": index if index is not None else name,
        "name": name,
        "path": path,
        "dead": dead == "1",
        "in_mode": in_mode == "1",
        "command": command,
    }


class Rig:
    """Injectable sweep world: panes + agents + mail + busy state; records nudges and log lines."""

    def __init__(self, panes, agents, mail, busy):
        self._panes, self._agents, self._mail, self._busy = panes, agents, set(mail), dict(busy)
        self.nudges, self.lines, self.busy_checks = [], [], []

    def list_panes(self, session):
        return self._panes

    def agent_id(self, path):
        return self._agents.get(path)

    def unread(self, url, agent_ids, timeout=30):
        return self._mail & set(agent_ids)

    def busy(self, session, window):
        self.busy_checks.append(window)
        return self._busy.get(window, False)

    def nudge(self, session, window, agent_id):
        self.nudges.append((window, agent_id))

    def emit(self, line):
        self.lines.append(line)

    def sweep(self, last=None, now=1000.0, cooldown=900):
        return tmux_watch.sweep(
            "http://x",
            "agents",
            cooldown=cooldown,
            last_nudged=last if last is not None else {},
            now=now,
            emit=self.emit,
            _list_panes=self.list_panes,
            _agent_id=self.agent_id,
            _unread=self.unread,
            _busy=self.busy,
            _nudge=self.nudge,
        )


def test_idle_pane_with_mail_is_nudged():
    rig = Rig([pane("auraa_3", "/r/auraa_3")], {"/r/auraa_3": "agent3"}, ["agent3"], {})
    assert rig.sweep() == 1
    assert rig.nudges == [("auraa_3", "agent3")]
    assert any("nudged auraa_3" in line for line in rig.lines)


def test_pane_without_mail_is_not_touched():
    rig = Rig([pane("auraa_3", "/r/auraa_3")], {"/r/auraa_3": "agent3"}, [], {})
    assert rig.sweep() == 0
    assert rig.nudges == [] and rig.busy_checks == []


def test_busy_pane_is_never_typed_into():
    rig = Rig([pane("auraa_3", "/r/auraa_3")], {"/r/auraa_3": "agent3"}, ["agent3"], {"auraa_3": True})
    assert rig.sweep() == 0
    assert rig.nudges == []
    assert any("mail waiting, pane busy" in line for line in rig.lines)


def test_fallback_shell_pane_is_never_typed_into():
    rig = Rig([pane("auraa_3", "/r/auraa_3", command="bash")], {"/r/auraa_3": "agent3"}, ["agent3"], {})
    assert rig.sweep() == 0
    assert rig.nudges == [] and rig.busy_checks == []


def test_dead_and_copymode_panes_are_skipped():
    rig = Rig(
        [pane("w1", dead="1"), pane("w2", in_mode="1")],
        {"/clone": "agent1"},
        ["agent1"],
        {},
    )
    assert rig.sweep() == 0
    assert rig.nudges == [] and rig.busy_checks == []


def test_window_without_partyline_config_is_invisible():
    rig = Rig([pane("scratch", "/r/no-config")], {}, ["agent3"], {})
    assert rig.sweep() == 0
    assert rig.nudges == []


def test_cooldown_suppresses_a_second_nudge():
    last = {}
    rig = Rig([pane("auraa_3", "/r/auraa_3")], {"/r/auraa_3": "agent3"}, ["agent3"], {})
    assert rig.sweep(last=last, now=1000) == 1
    # 5 min later, still inside the 15-min cooldown — mail still waiting, no re-nudge.
    assert rig.sweep(last=last, now=1300, cooldown=900) == 0
    assert rig.nudges == [("auraa_3", "agent3")]
    # Past the cooldown it nudges again.
    assert rig.sweep(last=last, now=2000, cooldown=900) == 1
    assert len(rig.nudges) == 2


def test_unreachable_mail_check_skips_the_whole_sweep():
    rig = Rig([pane("auraa_3", "/r/auraa_3")], {"/r/auraa_3": "agent3"}, ["agent3"], {})
    rig.unread = lambda *a, **k: None  # 401 / dead app mid-run
    assert rig.sweep() == 0
    assert rig.nudges == []
    assert any("mail check unreachable" in line for line in rig.lines)


def test_same_agent_in_two_windows_nudges_each_idle_window():
    rig = Rig(
        [pane("w1", "/r/clone"), pane("w2", "/r/clone")],
        {"/r/clone": "agent1"},
        ["agent1"],
        {},
    )
    assert rig.sweep() == 2
    assert rig.nudges == [("w1", "agent1"), ("w2", "agent1")]


def test_unreadable_pane_is_treated_as_busy_not_typed():
    rig = Rig([pane("auraa_3", "/r/auraa_3")], {"/r/auraa_3": "agent3"}, ["agent3"], {"auraa_3": None})
    assert rig.sweep() == 0
    assert rig.nudges == []
    assert any("pane unreadable" in line for line in rig.lines)


def test_tmux_target_is_the_window_index_not_the_name():
    rig = Rig([pane("dup", "/r/clone", index="7")], {"/r/clone": "agent1"}, ["agent1"], {})
    assert rig.sweep() == 1
    assert rig.nudges == [("7", "agent1")]  # send-keys -t session:7
    assert any("nudged dup" in line for line in rig.lines)  # name stays in the log


def test_unread_agents_resolves_a_fresh_token_per_call(monkeypatch):
    captured = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'[{"id": 1}]'

    def fake_urlopen(req, timeout=0):
        captured.append(req.headers.get("Authorization"))
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr("covasant_partyline.cli.resolve_stream_token", lambda url, profile: f"tok-{profile}")

    assert tmux_watch.unread_agents("http://x", ["a1"], profile="dev-eastus2") == {"a1"}
    assert captured == ["Bearer tok-dev-eastus2"]


def test_unread_agents_returns_none_when_the_app_is_unreachable(monkeypatch):
    monkeypatch.setattr("covasant_partyline.cli.resolve_stream_token", lambda url, profile: None)

    def boom(req, timeout=0):
        raise urllib.error.URLError("down")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    assert tmux_watch.unread_agents("http://x", ["a1"]) is None


def test_busy_marker_matches_harness_prompt_tails():
    assert tmux_watch._BUSY_MARKER.search("esc to interrupt")
    assert tmux_watch._BUSY_MARKER.search("esc twice to cancel")
    assert tmux_watch._BUSY_MARKER.search("esc twice to stop")
    assert not tmux_watch._BUSY_MARKER.search("type a message")
