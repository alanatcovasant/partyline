"""Unit tests for the retention job (covasant_partyline_jobs.main).

Verifies the statement *sequence* — archive INSERT, reply_to detach UPDATE,
DELETE, single commit — without a database, by faking psycopg.connect.
The transactional guarantee (archive and prune together) is exactly the
ordering + single-commit behavior asserted here.
"""

import sys

import pytest

from covasant_partyline_jobs import main as job


class FakeCursor:
    def __init__(self, log):
        self.log = log
        self.rowcount = 3

    def execute(self, sql, params=None):
        # The archive INSERT is a psycopg Composed object (its column list is quoted).
        text = sql.as_string(None) if hasattr(sql, "as_string") else sql
        self.log.append(" ".join(text.split()))

    def fetchone(self):
        return (3,)

    def fetchall(self):
        # Column lookup used before the archive INSERT: the archive has every live column.
        return [("messages", "id"), ("messages", "summary"), ("messages_archive", "id"), ("messages_archive", "summary")]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeConn:
    def __init__(self, log):
        self.log = log
        self.commits = 0

    def cursor(self):
        return FakeCursor(self.log)

    def commit(self):
        self.commits += 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture()
def fake_pg(monkeypatch):
    log = []
    conn = FakeConn(log)
    monkeypatch.setattr(job.psycopg, "connect", lambda conninfo, **kw: conn)
    monkeypatch.setenv("PARTYLINE_PG_CONNINFO", "host=fake")  # bypass SDK entirely
    return log, conn


def _data(log):
    """The statements that move data. The job also runs a column lookup and a SHOW for logging;
    those are not part of the archive/prune sequence these tests check."""
    return [s for s in log if "information_schema" not in s and not s.startswith("SHOW ")]


def test_archive_then_detach_then_delete(fake_pg, monkeypatch):
    log, conn = fake_pg
    monkeypatch.setattr(sys, "argv", ["job", "--retention-days", "30"])
    job.main()

    data = _data(log)
    assert len(data) == 3
    assert data[0].startswith("INSERT INTO partyline.messages_archive")
    assert "ON CONFLICT (id) DO NOTHING" in data[0]
    assert data[1].startswith("UPDATE partyline.messages SET reply_to_id = NULL")
    assert data[2].startswith("DELETE FROM partyline.messages")
    # archive+prune commit together: one commit, after all three statements
    assert conn.commits == 1


def test_dry_run_only_counts(fake_pg, monkeypatch, capsys):
    log, conn = fake_pg
    monkeypatch.setattr(sys, "argv", ["job", "--retention-days", "30", "--dry-run"])
    job.main()

    data = _data(log)
    assert len(data) == 1
    assert data[0].startswith("SELECT count(*) FROM partyline.messages")
    assert conn.commits == 0
    assert "Would delete 3" in capsys.readouterr().out


def test_all_statements_schema_qualified(fake_pg, monkeypatch):
    log, _ = fake_pg
    monkeypatch.setattr(sys, "argv", ["job"])
    job.main()
    for stmt in _data(log):
        assert "partyline.messages" in stmt  # never unqualified (pre-fix regression)
