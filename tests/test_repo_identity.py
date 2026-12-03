"""Sprint repository identity canonicalization and duplicate-row merge tests (#36)."""

from datetime import datetime, timezone

from app import sprint
from app.repo_identity import canonical_repo, merge_sprint_item_rows, migrate_sprint_item_repos


def _row(repo, ident, **overrides):
    row = {
        "id": ident,
        "sprint_number": 18,
        "repo": repo,
        "issue_number": 482,
        "title": None,
        "origin": "touched",
        "stage": "1d",
        "points": 0,
        "owner": None,
        "validator_script": None,
        "latest_result": None,
        "latest_build_stamp": None,
        "latest_evidence_url": None,
        "prs": [],
        "metadata": {},
        "first_touched_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "last_touched_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "updated_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }
    row.update(overrides)
    return row


def test_canonical_repo_folds_org_move_and_case():
    assert canonical_repo("alanatcovasant/Aura") == "covasant/Aura"
    assert canonical_repo("COVASANT/AURA") == "covasant/Aura"
    assert canonical_repo("covasant/aura") == "covasant/Aura"
    assert canonical_repo("covasant/aura-web") == "covasant/aura-web"


def test_record_event_canonicalizes_repo_before_lookup_and_insert(monkeypatch):
    calls = []

    class Result:
        def __init__(self, row=None):
            self.row = row

        def fetchone(self):
            return self.row

    class FakeConn:
        def execute(self, sql, params=None):
            norm = " ".join(sql.split())
            calls.append((norm, params))
            if norm.startswith("SELECT sprint_number FROM sprints"):
                return Result({"sprint_number": 18})
            if norm.startswith("INSERT INTO sprint_events"):
                return Result({"repo": params[2], "issue_number": params[1]})
            if norm.startswith("SELECT * FROM sprint_items"):
                return Result(None)
            return Result()

        def commit(self):
            pass

    class FakePool:
        def connection(self):
            class Ctx:
                def __enter__(self):
                    return conn

                def __exit__(self, *args):
                    return False

            return Ctx()

    conn = FakeConn()
    monkeypatch.setattr(sprint.db, "get_pool", lambda: FakePool())

    import app.events as events

    monkeypatch.setattr(events, "emit_internal", lambda *args, **kwargs: None)

    out = sprint.record_event(
        18,
        sprint.SprintEventCreate(issue_number=482, repo="alanatcovasant/Aura", event_type="claimed", agent_id="agent"),
    )
    assert out["event"]["repo"] == "covasant/Aura"

    event_insert = next(params for sql, params in calls if sql.startswith("INSERT INTO sprint_events"))
    item_lookup = next(params for sql, params in calls if sql.startswith("SELECT * FROM sprint_items"))
    item_insert = next(params for sql, params in calls if sql.startswith("INSERT INTO sprint_items"))
    assert event_insert[2] == "covasant/Aura"
    assert item_lookup[1] == "covasant/Aura"
    assert item_insert[1] == "covasant/Aura"


def test_seed_items_canonicalizes_duplicate_repos_to_one_identity(monkeypatch):
    calls = []

    class Result:
        def fetchone(self):
            return {"is_insert": True}

    class FakeConn:
        def execute(self, sql, params=None):
            norm = " ".join(sql.split())
            calls.append((norm, params))
            if norm.startswith("SELECT sprint_number FROM sprints"):
                return type("R", (), {"fetchone": lambda self: {"sprint_number": 18}})()
            if norm.startswith("INSERT INTO sprint_items"):
                return Result()
            return Result()

        def commit(self):
            pass

    class FakePool:
        def connection(self):
            class Ctx:
                def __enter__(self):
                    return conn

                def __exit__(self, *args):
                    return False

            return Ctx()

    conn = FakeConn()
    monkeypatch.setattr(sprint.db, "get_pool", lambda: FakePool())
    batch = sprint.SprintSeedBatch(
        sprint_number=18,
        items=[
            sprint.SprintItemSeed(issue_number=482, repo="alanatcovasant/Aura", title="old"),
            sprint.SprintItemSeed(issue_number=482, repo="COVASANT/AURA", title="new"),
        ],
    )
    out = sprint.seed_items(batch)
    assert out["total"] == 2
    inserts = [params for sql, params in calls if sql.startswith("INSERT INTO sprint_items")]
    assert len(inserts) == 2
    assert [params[1] for params in inserts] == ["covasant/Aura", "covasant/Aura"]


def test_merge_sprint_item_rows_preserves_evidence_prs_and_metadata():
    old = _row(
        "alanatcovasant/Aura",
        "old",
        title="Fix the bug",
        origin="committed",
        stage="2",
        points=3,
        owner="alan_aura_1",
        validator_script="./validate.sh",
        latest_result="PASS",
        latest_build_stamp="build-old",
        latest_evidence_url="https://evidence",
        prs=[101, 102],
        metadata={"source": "seed", "nested": {"old": True}},
        first_touched_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        last_touched_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    new = _row(
        "covasant/Aura",
        "new",
        points=5,
        prs=[102, 103],
        metadata={"nested": {"new": True}, "owner_note": "kept"},
        first_touched_at=datetime(2026, 1, 3, tzinfo=timezone.utc),
        last_touched_at=datetime(2026, 1, 4, tzinfo=timezone.utc),
        created_at=datetime(2026, 1, 3, tzinfo=timezone.utc),
    )

    merged = merge_sprint_item_rows([old, new])
    assert merged["id"] == "new"  # exact canonical-spelling row is keeper
    assert merged["repo"] == "covasant/Aura"
    assert merged["title"] == "Fix the bug"
    assert merged["origin"] == "committed"
    assert merged["stage"] == "2"
    assert merged["points"] == 5
    assert merged["owner"] == "alan_aura_1"
    assert merged["validator_script"] == "./validate.sh"
    assert merged["latest_result"] == "PASS"
    assert merged["latest_build_stamp"] == "build-old"
    assert merged["latest_evidence_url"] == "https://evidence"
    assert merged["prs"] == [101, 102, 103]
    assert merged["metadata"] == {"source": "seed", "nested": {"old": True, "new": True}, "owner_note": "kept"}
    assert merged["first_touched_at"] == datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert merged["last_touched_at"] == datetime(2026, 1, 4, tzinfo=timezone.utc)
    assert merged["created_at"] == datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_migrate_sprint_item_repos_updates_keeper_and_deletes_duplicates():
    rows = [
        _row("alanatcovasant/Aura", "old", title="kept", prs=[1], metadata={"a": 1}),
        _row("covasant/Aura", "new", prs=[2], metadata={"b": 2}),
    ]
    executed = []

    class Cursor:
        def execute(self, sql, params=None):
            executed.append((" ".join(sql.split()), params))
            return self

        def fetchall(self):
            return rows

    class Conn:
        def cursor(self, row_factory=None):
            return Cursor()

        def transaction(self):
            class Tx:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            return Tx()

    conn = Conn()
    stats = migrate_sprint_item_repos(conn)
    assert stats["scanned"] == 2
    assert stats["groups_changed"] == 1
    assert stats["rows_merged"] == 1

    update = next(params for sql, params in executed if sql.startswith("UPDATE sprint_items") )
    delete = next(params for sql, params in executed if sql.startswith("DELETE FROM sprint_items"))
    assert update[0] == "covasant/Aura"
    assert update[1] == "kept"
    assert update[-1] == "new"
    assert delete == ("old",)
