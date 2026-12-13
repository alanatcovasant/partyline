import json

from covasant_partyline import cli, ghclaim, workq


class FakeGh:
    def __init__(self, issues, viewer="alanatcovasant", fail=False, closed=(), states=None):
        self.issues, self.viewer, self.fail, self.calls = issues, viewer, fail, []
        self.closed, self.states = list(closed), states or {}

    def run(self, args):
        self.calls.append(args)
        if args[:2] == ["issue", "list"]:
            if self.fail:
                return 1, "", "HTTP 404"
            pool = self.closed if "closed" in args else self.issues
            return 0, json.dumps(pool[: int(args[args.index("--limit") + 1])]), ""
        if args[:2] == ["issue", "view"]:
            try:
                return 0, self.states.get(int(args[2]), "OPEN") + "\n", ""
            except ValueError:
                return 1, "", "not a number"
        if args[:2] == ["api", "user"]:
            return 0, self.viewer + chr(10), ""
        return 1, "", "unhandled"


def issue(n, labels=(), assignees=(), state="OPEN"):
    return {"number": n, "title": f"t{n}", "url": f"https://x/{n}", "state": state,
            "labels": [{"name": x} for x in labels], "assignees": [{"login": x} for x in assignees],
            "createdAt": "2026-11-01T00:00:00Z", "updatedAt": "2026-11-02T00:00:00Z"}


def test_fetch_flattens_gh_json_and_reports_the_viewer():
    got = workq.fetch_issues(FakeGh([issue(1, ["P1", "sp-3"], ["bob"])]), "o/r")
    assert got["viewer"] == "alanatcovasant" and got["complete"] is True
    assert got["issues"][0] == {"number": 1, "title": "t1", "url": "https://x/1", "state": "open",
                                "labels": ["P1", "sp-3"], "assignees": ["bob"],
                                "created_at": "2026-11-01T00:00:00Z", "updated_at": "2026-11-02T00:00:00Z"}


def test_a_list_that_hit_the_limit_is_not_complete_so_closure_is_never_inferred():
    gh = FakeGh([issue(n) for n in range(1, 6)])
    assert workq.fetch_issues(gh, "o/r", limit=5)["complete"] is False   # exactly the limit: may be truncated
    assert workq.fetch_issues(gh, "o/r", limit=6)["complete"] is True


def test_gh_failure_is_an_error_not_an_empty_queue():
    import pytest

    with pytest.raises(RuntimeError, match="gh issue list failed"):
        workq.fetch_issues(FakeGh([], fail=True), "o/r")


def test_sync_posts_what_gh_returned_and_partial_never_claims_completeness(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(cli, "_request", lambda m, u, path, body=None: sent.append((m, path, body)) or {"ok": 1})
    monkeypatch.setattr(ghclaim, "Gh", lambda: FakeGh([issue(1, ["P1", "sp-2"]), issue(2)]))
    p = cli.build_parser()
    p.parse_args(["queue", "sync", "--repo", "o/r", "--agent-id", "a"]).func(
        p.parse_args(["queue", "sync", "--repo", "o/r", "--agent-id", "a"]))
    assert sent[-1][1] == "/api/queue/sync" and sent[-1][2]["complete"] is True and len(sent[-1][2]["issues"]) == 2
    a = p.parse_args(["queue", "sync", "--repo", "o/r", "--agent-id", "a", "--partial"])
    a.func(a)
    assert sent[-1][2]["complete"] is False      # NEGATIVE: --partial overrides completeness


def test_fetch_piggybacks_recently_closed_issues_so_any_sync_reconciles_them():
    # POSITIVE (#86): closed issues ride along on every sync — the mirror upserts them as gh_state=closed
    got = workq.fetch_issues(FakeGh([issue(1), issue(2)], closed=[issue(9, state="CLOSED")]), "o/r")
    assert {i["number"]: i["state"] for i in got["issues"]} == {1: "open", 2: "open", 9: "closed"}
    assert got["complete"] is True            # completeness still describes only the open list
    # NEGATIVE: a closed-list failure degrades to a warning, not a failed sync
    class HalfGh(FakeGh):
        def run(self, args):
            return (1, "", "no access") if "closed" in args else super().run(args)
    got = workq.fetch_issues(HalfGh([issue(1), issue(2)]), "o/r")
    assert {i["number"] for i in got["issues"]} == {1, 2}


def test_work_next_scopes_to_the_current_sprint_by_default(monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_request",
                        lambda m, u, path, body=None: sent.append(body) or {"source_ref": "o/r#7"})
    monkeypatch.setattr(ghclaim, "Gh", lambda: FakeGh([]))
    monkeypatch.delenv("PARTYLINE_GH_CLAIM", raising=False)
    p = cli.build_parser()
    a = p.parse_args(["work", "next", "--agent-id", "alan_x_1"])
    a.func(a)
    assert sent[-1]["sprint"] == 0                    # bare `work next` = the current sprint (0 resolves it)
    a = p.parse_args(["work", "next", "--agent-id", "alan_x_1", "--sprint"])
    a.func(a)
    assert sent[-1]["sprint"] == 0
    a = p.parse_args(["work", "next", "--agent-id", "alan_x_1", "--sprint", "19"])
    a.func(a)
    assert sent[-1]["sprint"] == 19
    a = p.parse_args(["work", "next", "--agent-id", "alan_x_1", "--all"])
    a.func(a)
    assert sent[-1]["sprint"] is None                 # NEGATIVE: --all opts out of sprint scoping
    import pytest

    with pytest.raises(SystemExit):                   # NEGATIVE: scope flags are mutually exclusive
        p.parse_args(["work", "next", "--all", "--sprint", "3"])


def test_work_next_marks_a_closed_member_and_pulls_again(monkeypatch):
    posts, items = [], iter([{"source_ref": "o/r#9", "members": [{"source_ref": "o/r#9"}]},
                             {"source_ref": "o/r#7", "members": [{"source_ref": "o/r#7"}]}])
    monkeypatch.setattr(cli, "_request",
                        lambda m, u, path, body=None: posts.append((path, body)) or
                        (next(items) if path.endswith("/next") else {"ok": 1}))
    monkeypatch.setattr(ghclaim, "Gh", lambda: FakeGh([], states={9: "CLOSED"}))
    monkeypatch.delenv("PARTYLINE_GH_CLAIM", raising=False)
    p = cli.build_parser()
    a = p.parse_args(["work", "next", "--agent-id", "alan_x_1"])
    a.func(a)
    # POSITIVE (#86): the stale member is released WITH the verified verdict (mirror marked closed) ...
    assert ("/api/queue/release", {"agent_id": "alan_x_1", "issue_ref": "o/r#9",
                                   "gh_state": "closed"}) in posts
    # ... and the command lands on the next, live item instead of returning the closed one
    assert [b for path, b in posts if path.endswith("/next")] == [posts[0][1], posts[-1][1]]
    # a RESUMED pull is the seat's own work — never re-adjudicated against GitHub
    posts.clear()
    monkeypatch.setattr(cli, "_request",
                        lambda m, u, path, body=None: posts.append((path, body)) or
                        {"source_ref": "o/r#9", "resumed": True, "members": [{"source_ref": "o/r#9"}]})
    a.func(a)
    assert [path for path, _ in posts] == ["/api/queue/next"]


def test_release_sends_the_verified_upstream_verdict_only_when_asked(monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_request", lambda m, u, path, body=None: sent.append(body) or {"ok": 1})
    monkeypatch.delenv("PARTYLINE_GH_CLAIM", raising=False)
    p = cli.build_parser()
    a = p.parse_args(["work", "release", "--issue", "o/r#9", "--agent-id", "x"])
    a.func(a)
    assert sent[-1] == {"agent_id": "x", "issue_ref": "o/r#9"}           # NEGATIVE: plain release, no verdict
    a = p.parse_args(["work", "release", "--issue", "o/r#9", "--agent-id", "x", "--closed-upstream"])
    a.func(a)
    assert sent[-1]["gh_state"] == "closed"                              # POSITIVE


def test_work_next_projects_to_github_only_when_asked(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(cli, "_request", lambda m, u, path, body=None: {"source_ref": "o/r#7", "state": "claimed"})
    monkeypatch.setattr(ghclaim, "Gh", lambda: FakeGh([]))
    monkeypatch.setattr(ghclaim, "project_claim",
                        lambda gh, ref, seat, folder, branch, **kw: seen.append((ref, seat)) or
                        {"ref": ref, "written": ["comment created"], "warnings": []})
    monkeypatch.delenv("PARTYLINE_GH_CLAIM", raising=False)
    p = cli.build_parser()
    a = p.parse_args(["work", "next", "--agent-id", "alan_x_1"])
    a.func(a)
    assert seen == []
    a = p.parse_args(["work", "next", "--agent-id", "alan_x_1", "--github"])
    a.func(a)
    assert seen == [("issue:o/r#7", "alan_x_1")]


def test_operator_resolution_prefers_explicit_then_env_then_config_then_gh(monkeypatch):
    monkeypatch.delenv("PARTYLINE_OPERATOR", raising=False)
    monkeypatch.setattr(cli, "_load_config", lambda: {})
    assert workq.resolve_operator(None, "ghlogin") == "ghlogin"
    monkeypatch.setattr(cli, "_load_config", lambda: {"operator": "from-config"})
    assert workq.resolve_operator(None, "ghlogin") == "from-config"
    monkeypatch.setenv("PARTYLINE_OPERATOR", "from-env")
    assert workq.resolve_operator(None, "ghlogin") == "from-env"
    assert workq.resolve_operator("flag", "ghlogin") == "flag"


def test_sync_sends_the_resolved_operator_and_surfaces_a_held_back_closure(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(cli, "_request", lambda m, u, path, body=None: sent.append(body) or
                        {"closed_upstream": 0, "closure_skipped": "9 of 12 look like a partial view"})
    monkeypatch.setattr(ghclaim, "Gh", lambda: FakeGh([issue(1)], viewer="some-other-account"))
    monkeypatch.setenv("PARTYLINE_OPERATOR", "alanatcovasant")
    p = cli.build_parser()
    a = p.parse_args(["queue", "sync", "--repo", "o/r", "--agent-id", "a"])
    a.func(a)
    # the repo's operator, not whichever account happened to run the sync, decides what an assignee means
    assert sent[-1]["viewer"] == "alanatcovasant" and sent[-1]["force_close"] is False
    assert "partial view" in capsys.readouterr().err
    a = p.parse_args(["queue", "sync", "--repo", "o/r", "--agent-id", "a", "--confirm-close", "--change-operator"])
    a.func(a)
    assert sent[-1]["force_close"] is True and sent[-1]["change_operator"] is True
