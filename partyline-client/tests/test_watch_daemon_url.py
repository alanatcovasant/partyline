"""partyline#92 — watch/tmux-watch must never silently sweep localhost:8000.

The daemons' natural cwd is NOT a clone (a pane spawned inside one can nudge
itself), so the .partyline/config.json walk-up finds nothing and the old chain
fell to the localhost default — a watcher that logged 'mail check unreachable'
and skipped every sweep forever. The chain now extends to ~/.partyline/user.json
(the machine-level onboarding file written by `partyline setup`) and refuses
loudly when nothing resolves anywhere.
"""

import pytest

from covasant_partyline import cli
from covasant_partyline import tmux_watch


@pytest.fixture
def blank_sources(monkeypatch):
    """No clone config, no env URL — each test decides what user.json holds."""
    monkeypatch.delenv("PARTYLINE_URL", raising=False)
    monkeypatch.setenv("PARTYLINE_TOKEN", "tok")  # skip the token mint entirely
    monkeypatch.setattr(cli, "_load_config", lambda: {})
    monkeypatch.setattr(cli, "_drop_stale_env_token", lambda *_a: None)
    return monkeypatch


def test_tmux_watch_resolves_user_json_url(blank_sources):
    captured = {}
    blank_sources.setattr(
        cli, "_load_user_config",
        lambda: {"url": "https://app.example.com", "profile": "dev-eastus2"},
    )
    # Lazy `from . import tmux_watch` inside build_parser picks up the patch.
    blank_sources.setattr(
        tmux_watch, "cmd_tmux_watch", lambda a: captured.update(url=a.url, profile=a.profile)
    )
    cli.main(["tmux-watch", "--once"])
    assert captured["url"] == "https://app.example.com"
    # The profile that mints the token comes from the same user.json, not the
    # ambient default that would 401 on another workspace.
    assert captured["profile"] == "dev-eastus2"


def test_tmux_watch_refuses_loudly_with_no_url_anywhere(blank_sources):
    called = []
    blank_sources.setattr(cli, "_load_user_config", lambda: {})
    blank_sources.setattr(tmux_watch, "cmd_tmux_watch", lambda a: called.append(a))
    # A string SystemExit prints to stderr and exits 1 when it reaches a real
    # interpreter; in-process it rides the exception object.
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["tmux-watch", "--once"])
    assert called == []
    assert "no app URL resolved" in str(excinfo.value)
    assert "PARTYLINE_URL" in str(excinfo.value)


def test_watch_command_is_also_guarded(blank_sources):
    called = []
    blank_sources.setattr(cli, "_load_user_config", lambda: {})
    blank_sources.setattr(cli, "cmd_watch", lambda a: called.append(a))
    with pytest.raises(SystemExit):
        cli.main(["watch", "--exit-on-mention", "me", "--timeout", "1"])
    assert called == []


def test_clone_config_still_beats_user_json(blank_sources):
    captured = {}
    blank_sources.setattr(cli, "_load_config", lambda: {"url": "https://clone-cfg.example"})
    blank_sources.setattr(cli, "_load_user_config", lambda: {"url": "https://user-cfg.example"})
    blank_sources.setattr(tmux_watch, "cmd_tmux_watch", lambda a: captured.update(url=a.url))
    cli.main(["tmux-watch", "--once"])
    assert captured["url"] == "https://clone-cfg.example"


def test_explicit_flag_and_env_beat_user_json(blank_sources):
    captured = {}
    blank_sources.setattr(cli, "_load_user_config", lambda: {"url": "https://user-cfg.example"})
    blank_sources.setattr(tmux_watch, "cmd_tmux_watch", lambda a: captured.update(url=a.url))
    cli.main(["--url", "https://flag.example", "tmux-watch", "--once"])
    assert captured["url"] == "https://flag.example"

    blank_sources.setenv("PARTYLINE_URL", "https://env.example")
    cli.main(["tmux-watch", "--once"])
    assert captured["url"] == "https://env.example"


def test_non_daemon_subcommand_keeps_the_localhost_default(blank_sources):
    captured = {}
    blank_sources.setattr(cli, "cmd_agents", lambda a: captured.update(url=a.url))
    cli.main(["agents"])
    assert captured["url"] == "http://localhost:8000"
