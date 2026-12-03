import pytest

from covasant_partyline import cli
from covasant_partyline.standup import parse_since, to_markdown

SAMPLE = {
    "since_hours": 24, "window_start": "2026-01-01T00:00:00Z", "sprint": None,
    "totals": {"people": 1, "agents": 2, "shipped_points": 5, "completed": 1,
               "in_flight": 1, "open_blockers": 0, "waiting_on": 0},
    "people": [{"owner": "alan", "agents": ["a1", "a2"], "human_note": None,
                "completed": [{"kind": "sprint", "title": "shipped thing", "issue_ref": "o/r#1"}],
                "in_flight": [{"kind": "progress", "title": "doing it", "issue_ref": None}],
                "blocked": [], "waiting_on": []}],
}


def _go(argv, monkeypatch, captured):
    monkeypatch.setattr(cli, "_request", lambda *a: captured.append(a) or SAMPLE)
    args = cli.build_parser().parse_args(argv)
    return args.func(args)


def test_standup_queries_the_api_with_owner_and_window(monkeypatch):
    captured = []
    out = _go(["standup", "--owner", "alan", "--since", "48h"], monkeypatch, captured)
    method, _, path = captured[0]
    assert method == "GET" and path.startswith("/api/standup?")
    assert "since_hours=48" in path and "owner=alan" in path
    assert out["totals"]["shipped_points"] == 5


def test_parse_since_accepts_hours_and_rejects_out_of_range():
    assert parse_since("48h") == 48 and parse_since("24") == 24
    for bad in ("0h", "721h", "-3"):
        with pytest.raises(ValueError):
            parse_since(bad)


def test_markdown_renders_people_sections_and_refs():
    md = to_markdown(SAMPLE)
    assert "# Daily standup" in md and "## alan (2 agents)" in md
    assert "[sprint] shipped thing (o/r#1)" in md and "### Blocked" in md and "- —" in md
