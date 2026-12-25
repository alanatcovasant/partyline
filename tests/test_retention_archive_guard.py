"""Retention job archive guard (#127). Unit tests with a fake cursor: no database.

The job archives by name, not by position, and must refuse to archive when the archive table lacks a
live column. A positional copy would mis-map values silently after a schema drift.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from covasant_partyline_jobs import main as job  # noqa: E402


class FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, sql, params=None):
        return None

    def fetchall(self):
        return self._rows


def _columns(live, archive):
    return [("messages", c) for c in live] + [("messages_archive", c) for c in archive]


def test_archive_uses_the_shared_columns_in_a_stable_order():
    cur = FakeCursor(_columns(["id", "summary", "payload"], ["payload", "id", "summary"]))
    assert job._shared_columns(cur) == ["id", "payload", "summary"]


def test_archive_missing_a_live_column_is_refused():
    cur = FakeCursor(_columns(["id", "summary", "event_time"], ["id", "summary"]))
    with pytest.raises(RuntimeError, match="event_time"):
        job._shared_columns(cur)


def test_archive_with_extra_columns_is_allowed():
    # The archive may keep extra history columns; only a missing live column is unsafe.
    cur = FakeCursor(_columns(["id", "summary"], ["id", "summary", "note"]))
    assert job._shared_columns(cur) == ["id", "summary"]
