"""Post-deploy check: Databricks cost-attribution tags on every partyline surface.

    python scripts/validate_activity_tags.py [profile] [app-url]

Intent: a DBU/CU consumption bump must attribute back to this service AND to the
activity that drove it. Every Lakebase connection the app opens carries
application_name=partyline; request-scoped work refines it to
partyline.<activity> (messaging/validation/triage/coordination/reporting/mcp)
via the HTTP middleware -> contextvar -> per-checkout stamp in db.py. Internal
callers carry fixed names: partyline.notify (LISTEN fan-out),
partyline.deploy (migrate_schema.py), partyline.retention (retention job).
Jobs carry strict party-prefixed tags `{party_product: partyline, party_activity: ...}` in the bundle.

Legs (all live — connects to Lakebase as the deploying user via the same
credential path as scripts/migrate_schema.py; needs `databricks` CLI + the
dev-eastus2 profile):
  POS1  the validator's own connection, opened with
        application_name=partyline.validation, shows that name in
        pg_stat_activity — the tag mechanism itself is visible.
  POS2  after firing app REST calls across route groups, at least one OTHER
        client backend shows a partyline.<activity> sub-tag — the
        middleware+pool stamping reached the deployed app.
  POS3  the retention + example jobs carry tags {party_product: partyline,
        party_activity: partyline_retention|partyline_example} (databricks jobs get).
  NEG1  no client backend owned by the app SP carries a non-'partyline%'
        application_name — the pre-fix state (untagged conns) is gone.

Prints PASS/FAIL per case; exits 1 on any failure, 2 if a leg was inconclusive.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

PROFILE = sys.argv[1] if len(sys.argv) > 1 else "dev-eastus2"
URL = (sys.argv[2] if len(sys.argv) > 2 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
ENDPOINT = os.environ.get("ENDPOINT_NAME",
                          "projects/partyline/branches/production/endpoints/primary")
APP_NAME = os.environ.get("APP_NAME", "mcp-covasant-partyline")

failed = []
inconclusive = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
    if not cond:
        failed.append(name)


def skip(name, detail):
    print(f"INCONCLUSIVE  {name}  ({detail})")
    inconclusive.append(name)


import psycopg  # noqa: E402
from databricks.sdk import WorkspaceClient  # noqa: E402

w = WorkspaceClient(profile=PROFILE, product="partyline", product_version="0.0.0")
ep = w.postgres.get_endpoint(name=ENDPOINT)
host = ep.status.hosts.host
me = w.current_user.me().user_name
token = w.postgres.generate_database_credential(endpoint=ENDPOINT).token

conn = psycopg.connect(
    f"host={host} port=5432 dbname=databricks_postgres user={me} sslmode=require "
    "application_name=partyline.validation",
    password=token, autocommit=True, connect_timeout=15,
)

# POS1 — the mechanism: our own tag is visible.
row = conn.execute(
    "SELECT application_name FROM pg_stat_activity WHERE pid = pg_backend_pid()"
).fetchone()
check("POS1: own connection shows application_name=partyline.validation",
      row and row[0] == "partyline.validation", repr(row))

# Fire app REST calls across route groups (read-only legs — no state changes).
tok = json.loads(subprocess.run(["databricks", "auth", "token", "-p", PROFILE],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                check=True).stdout)["access_token"]


def get(path):
    req = urllib.request.Request(f"{URL}{path}")
    req.add_header("Authorization", f"Bearer {tok}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    except Exception as e:
        return getattr(e, "code", 0)


fired = {
    get("/api/agents"): "coordination",
    get("/api/messages?limit=1"): "messaging",
    get("/api/metrics"): "reporting",
    get("/api/health"): "reporting",
}
time.sleep(1.0)

rows = conn.execute(
    "SELECT application_name, count(*) FROM pg_stat_activity "
    "WHERE datname = 'databricks_postgres' AND backend_type = 'client backend' "
    "GROUP BY 1 ORDER BY 2 DESC"
).fetchall()
names = {r[0]: r[1] for r in rows}
sub = {n: c for n, c in names.items() if n.startswith("partyline.") and n != "partyline.validation"}
check("POS2: app connections carry partyline.<activity> sub-tags",
      bool(sub), f"seen={names} fired_status={fired}")

# NEG1 — nothing owned by the app SP is untagged (the pre-fix state).
try:
    sp = w.apps.get(name=APP_NAME).service_principal_client_id
except Exception as e:
    sp = None
    skip("NEG1: app SP connections all carry partyline.* names", f"could not resolve app SP: {e}")
if sp:
    bad = conn.execute(
        "SELECT application_name, count(*) FROM pg_stat_activity "
        "WHERE datname = 'databricks_postgres' AND backend_type = 'client backend' "
        "AND usename = %s AND (application_name IS NULL OR application_name NOT LIKE 'partyline%%') "
        "GROUP BY 1",
        (sp,),
    ).fetchall()
    check("NEG1: no untagged connections owned by the app SP", not bad,
          f"untagged={bad} sp={sp}")

# POS3 — the jobs carry their tags in the deployed bundle. Dev-mode prefixes job
# names ("[dev <user>] partyline_retention"), so match by suffix; same-named
# orphans from earlier states get reported but only the tagged bundle-managed
# one is required.
want = {"partyline_retention": "partyline_retention", "partyline_example_progress": "partyline_example"}
try:
    tagged, untagged = {}, []
    for job in w.jobs.list():
        name = getattr(job.settings, "name", None) if job.settings else None
        for suffix in want:
            if name and name.endswith(suffix):
                t = dict(job.settings.tags or {})
                (tagged.setdefault(suffix, t) if t.get("party_product") == "partyline"
                 else untagged.append(name))
except Exception as e:
    skip("POS3: jobs carry party_product/party_activity tags", f"jobs.list failed: {e}")
else:
    check("POS3: retention + example jobs carry party_product/party_activity tags",
          all(tagged.get(suffix, {}).get("party_activity") == act for suffix, act in want.items()),
          f"tagged={tagged} same-named-untagged={untagged}")

conn.close()
print(f"\n{len(failed)} FAILED, {len(inconclusive)} inconclusive"
      if failed or inconclusive else "\nALL PASS")
sys.exit(1 if failed else (2 if inconclusive else 0))
