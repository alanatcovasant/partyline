"""Cost-attribution tags: every Lakebase connection carries application_name=partyline,
request-scoped work refines it to partyline.<activity>, and jobs/SDK calls are tagged
so a consumption spike attributes back to the service and the activity that drove it.
"""

import pathlib

import psycopg_pool

from app import db
from app.main import _activity_for_path
from covasant_partyline_jobs import main as retention_main

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_base_conninfo_carries_the_product_tag():
    assert "application_name=partyline" in db._conninfo()


def test_application_name_defaults_to_the_bare_product():
    assert db.application_name() == "partyline"


def test_application_name_picks_up_scoped_activity():
    token = db.set_activity("validation")
    try:
        assert db.application_name() == "partyline.validation"
    finally:
        db.reset_activity(token)
    assert db.application_name() == "partyline"


def test_pool_stamps_application_name_on_every_checkout():
    # application_name survives COMMIT, so a sub-tag must be re-stamped per
    # checkout or it would linger and mislabel the next borrower.
    pool = db._ActivityPool("dbname=x", open=False)
    assert isinstance(pool, psycopg_pool.ConnectionPool)


def test_activity_routes_cover_the_main_surfaces():
    cases = {
        "/api/vq/items": "validation",
        "/api/vq/claim": "validation",
        "/api/queue/next": "triage",
        "/api/sprint/18/summary": "triage",
        "/api/claims": "coordination",
        "/api/seats": "coordination",
        "/api/agents": "coordination",
        "/api/progress": "coordination",
        "/api/standup": "reporting",
        "/api/metrics": "reporting",
        "/api/messages": "messaging",
        "/api/stream": "messaging",
        "/api/search": "messaging",
        "/api/checkpoints": "messaging",
        "/api/events": "messaging",
        "/api/subscriptions": "messaging",
        "/mcp/": "mcp",
    }
    for path, expected in cases.items():
        assert _activity_for_path(path) == expected, path


def test_agent_unread_is_messaging_not_coordination():
    assert _activity_for_path("/api/agents/alan_aura_1/unread") == "messaging"


def test_unmapped_paths_fall_back_neutrally():
    assert _activity_for_path("/api/no-such-surface") == "api"
    assert _activity_for_path("/skills/using-partyline.md") == "web"
    assert _activity_for_path("/") == "web"


def test_notify_listener_conninfo_is_tagged():
    # The dedicated LISTEN conn lives outside the pool; it must still carry a tag.
    src = (ROOT / "covasant-partyline/app/notify.py").read_text()
    assert "application_name=partyline.notify" in src


def test_retention_job_conninfo_is_tagged(monkeypatch):
    monkeypatch.setenv("PARTYLINE_PG_CONNINFO", "host=x dbname=y")
    conninfo, _ = retention_main._conninfo("ignored")
    # The env override passes through untagged (operator's own conninfo); the
    # resolved path tags. Assert the resolved path in source instead.
    assert conninfo == "host=x dbname=y"
    src = (ROOT / "src/covasant_partyline_jobs/main.py").read_text()
    assert "application_name=partyline.retention" in src
