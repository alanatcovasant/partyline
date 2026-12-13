import json
import tempfile
from pathlib import Path
import pytest

from covasant_partyline import cli
from covasant_partyline.sprint import parse_tracker_markdown


@pytest.fixture()
def captured(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "resolve_agent_id", lambda: "alan_aura_1")

    def fake_req(method, base, path, body=None):
        calls.append((method, base, path, body))
        if "/items" in path:
            return [
                {"issue_number": 6851, "stage": "1a", "origin": "touched", "owner": "alanatcovasant", "points": 3, "title": "Idempotent bind"},
                {"issue_number": 6906, "stage": "1d", "origin": "touched", "owner": "Unassigned", "points": 5, "title": "Platform admin leak"},
            ]
        if path.endswith("/current") or "/sprint/" in path:
            return {"status": "ok", "sprint_number": 18}
        return {"status": "ok", "sprint_number": 18}

    monkeypatch.setattr(cli, "_request", fake_req)
    return calls


def _go(argv):
    args = cli.build_parser().parse_args(argv)
    return args.func(args)


SAMPLE_TRACKER_MD = """---
title: "Sprint 18 Tracking — Carry-over Ledger"
---

## 1. Committed queue

### 1a. Deployed, awaiting validation

| Issue | Work | Owner | Points | Sprint state | Evidence / next gate |
|---|---|---:|---:|---|---|
| [#6851](https://github.com/covasant/Aura/issues/6851) | Idempotent bind | alanatcovasant | 3 | DEPLOYED | PRs: #6855. scripts/validate/6851.py PASS on build.20261128.2158.b845fb3103 |
| [#6773](https://github.com/covasant/Aura/issues/6773) | Trashed space | alan_aura_7 | 2 | DEPLOYED | Carried over from Sprint 17. scripts/validate/6773.py |

### 1d. No fix merged yet

| Issue | Work | Owner | Points | Sprint state | Evidence / next gate |
|---|---|---:|---:|---|---|
| [#6906](https://github.com/covasant/Aura/issues/6906) | Platform admin leak | Unassigned | 5 | OPEN | Added, worked in the sprint with no ledger row. Blocked on review. |

### 2. Validated and closed in this sprint

| Issue | Work | Owner | Points | Sprint state | Evidence / next gate |
|---|---|---:|---:|---|---|
| [#6774](https://github.com/covasant/Aura/issues/6774) | Metadata discovered | alan_aura_0 | 3 | CLOSED | PR #6847. scripts/validate/6774.py PASS |
"""


def test_parse_tracker_markdown():
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(SAMPLE_TRACKER_MD)
        path = Path(f.name)

    try:
        parsed = parse_tracker_markdown(path, 18, default_repo="covasant/Aura")
        assert parsed["sprint_number"] == 18
        assert parsed["title"] == "Sprint 18 Tracking — Carry-over Ledger"
        items = parsed["items"]
        assert len(items) == 4

        i6851 = next(it for it in items if it["issue_number"] == 6851)
        assert i6851["stage"] == "1a"
        assert i6851["points"] == 3
        assert i6851["prs"] == [6855]
        assert i6851["validator_script"] == "scripts/validate/6851.py"
        assert i6851["latest_result"] == "PASS"
        assert "build.20261128.2158" in i6851["latest_build_stamp"]

        i6773 = next(it for it in items if it["issue_number"] == 6773)
        assert i6773["origin"] == "spillover"

        i6906 = next(it for it in items if it["issue_number"] == 6906)
        assert i6906["stage"] == "1d"
        assert i6906["origin"] == "touched"

        i6774 = next(it for it in items if it["issue_number"] == 6774)
        assert i6774["stage"] == "2"
    finally:
        path.unlink(missing_ok=True)


def test_cli_sprint_current(captured):
    _go(["sprint", "current"])
    method, _, path, _ = captured[0]
    assert method == "GET"
    assert path == "/api/sprint/current"


def test_cli_sprint_items(captured):
    _go(["sprint", "items", "--sprint", "18", "--stage", "1a", "--origin", "touched"])
    method, _, path, _ = captured[0]
    assert method == "GET"
    assert "/api/sprint/18/items?" in path
    assert "stage=1a" in path
    assert "origin=touched" in path


def test_cli_sprint_record_event(captured):
    _go([
        "sprint", "record-event",
        "--sprint", "18",
        "--issue", "6851",
        "--type", "validation_passed",
        "--result", "PASS",
        "--build", "1352",
        "--validator", "scripts/validate/6851.py",
        "--evidence-url", "https://github.com/covasant/Aura/issues/6851#issuecomment-12345",
        "--idempotency-key", "val-6851-1352-pass",
    ])
    method, _, path, body = captured[0]
    assert method == "POST"
    assert path == "/api/sprint/18/events"
    assert body["issue_number"] == 6851
    assert body["event_type"] == "validation_passed"
    assert body["result"] == "PASS"
    assert body["build_stamp"] == "1352"
    assert body["agent_id"] == "alan_aura_1"
    assert body["evidence_url"] == "https://github.com/covasant/Aura/issues/6851#issuecomment-12345"
    assert body["idempotency_key"] == "val-6851-1352-pass"


def test_cli_sprint_seed(captured):
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(SAMPLE_TRACKER_MD)
        path = Path(f.name)

    try:
        _go(["sprint", "seed", "18", str(path)])
        method, _, path_url, body = captured[0]
        assert method == "POST"
        assert path_url == "/api/sprint/18/seed"
        assert body["sprint_number"] == 18
        assert len(body["items"]) == 4
    finally:
        path.unlink(missing_ok=True)


def test_cli_sprint_reconcile(captured):
    _go(["sprint", "reconcile", "--sprint", "18"])
    method, _, path, _ = captured[0]
    assert method == "POST"
    assert path == "/api/sprint/18/reconcile"


def test_plan_label_sync():
    from covasant_partyline.sprint import plan_label_sync

    plan = plan_label_sync(
        board_nums={1, 2, 3, 4, 99},
        issue_labels={
            1: {"sprint-19"},
            2: {"bug"},
            3: {"sprint-18", "P1"},
            4: {"sprint-19", "sprint-18"},
            5: {"sprint-19"},
        },
        target_label="sprint-19",
    )
    assert plan["add"] == [2, 3]                       # 1 already labeled; 99 is missing, not added
    assert plan["strip"] == {3: ["sprint-18"], 4: ["sprint-18"]}
    assert plan["orphans"] == [5]                      # labeled at planning, never enrolled
    assert plan["missing"] == [99]                     # on the board, absent from the repo listing


def _fake_board(monkeypatch, items):
    monkeypatch.setattr(cli, "resolve_agent_id", lambda: "alan_aura_1")

    def fake_req(method, base, path, body=None):
        if "/items" in path:
            return items
        return {"status": "ok", "sprint_number": 19}

    monkeypatch.setattr(cli, "_request", fake_req)


class FakeGh:
    """Records calls; `issue list` answers with the canned label map."""

    def __init__(self, issues):
        self.issues = issues
        self.calls = []

    def run(self, args):
        self.calls.append(args)
        if args[:2] == ["issue", "list"]:
            return 0, json.dumps(self.issues), ""
        return 0, "", ""


def test_cli_sprint_sync_labels_dry_run(monkeypatch, capsys):
    from covasant_partyline import ghclaim

    _fake_board(monkeypatch, [{"issue_number": 1, "repo": "o/r"},
                              {"issue_number": 2, "repo": "o/r"},
                              {"issue_number": 3, "repo": "o/r"}])
    gh = FakeGh([
        {"number": 1, "labels": [{"name": "sprint-19"}]},
        {"number": 2, "labels": [{"name": "sprint-18"}]},
        {"number": 3, "labels": []},
        {"number": 7, "labels": [{"name": "sprint-19"}]},
    ])
    monkeypatch.setattr(ghclaim, "Gh", lambda: gh)
    _go(["sprint", "sync-labels", "--sprint", "19"])
    out = capsys.readouterr().out
    assert "DRY-RUN" in out
    assert "sprint-19" in out
    # no writes in a dry run
    assert all("edit" not in c for c in gh.calls)


def test_cli_sprint_sync_labels_apply(monkeypatch):
    from covasant_partyline import ghclaim

    _fake_board(monkeypatch, [{"issue_number": 2, "repo": "o/r"},
                              {"issue_number": 3, "repo": "o/r"}])
    gh = FakeGh([
        {"number": 2, "labels": [{"name": "sprint-18"}]},
        {"number": 3, "labels": [{"name": "sprint-19"}]},
    ])
    monkeypatch.setattr(ghclaim, "Gh", lambda: gh)
    _go(["sprint", "sync-labels", "--sprint", "19", "--repo", "o/r",
         "--apply", "--strip-stale"])
    edits = [c for c in gh.calls if c[:2] == ["issue", "edit"]]
    # issue 2 gets the target added and the stale label stripped in one edit
    assert edits == [
        ["issue", "edit", "2", "-R", "o/r",
         "--add-label", "sprint-19", "--remove-label", "sprint-18"],
    ]
    # issue 3 already converged — untouched
