#!/usr/bin/env python3
"""Validate the sprint navigator: GET /api/sprints rollup fields + SPA bundle wiring.

Requirements: Databricks profile dev-eastus2 authenticated (databricks auth login -p dev-eastus2).
Positive: /api/sprints carries per-sprint rollups (item_count, open/closed points) matching the
sprint_items truth; a populated sprint shows nonzero counts. Negative: an empty scratch sprint
rolls up zeros (not NULL/missing); the deployed SPA bundle contains the SprintList wiring.
"""
import json
import os
import subprocess
import sys
import urllib.request

APP_URL = "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com"

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))


def token():
    if os.environ.get("PARTYLINE_TOKEN"):
        return os.environ["PARTYLINE_TOKEN"]
    out = subprocess.run(
        ["databricks", "auth", "token", "-p", "dev-eastus2"],
        capture_output=True, text=True, check=True,
    ).stdout
    return json.loads(out)["access_token"]


TOK = token()


def get(path):
    req = urllib.request.Request(APP_URL + path, headers={"Authorization": f"Bearer {TOK}"})
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read())


def main():
    sprints = get("/api/sprints")
    check("sprints list non-empty", isinstance(sprints, list) and len(sprints) > 0, f"{len(sprints)} sprints")

    ROLLUP = {"item_count", "open_items", "closed_items", "open_points", "closed_points", "total_points"}
    missing = [s["sprint_number"] for s in sprints if not ROLLUP.issubset(s)]
    check("rollup fields present on every sprint", not missing, f"missing on: {missing[:5]}")

    # Positive: a populated sprint has nonzero items and consistent sums.
    populated = next((s for s in sprints if s.get("item_count", 0) > 10), None)
    check("populated sprint exists", populated is not None)
    if populated:
        n = populated["sprint_number"]
        sums_ok = populated["open_items"] + populated["closed_items"] == populated["item_count"]
        check(f"sprint {n} item rollup consistent", sums_ok,
              f"open={populated['open_items']} closed={populated['closed_items']} total={populated['item_count']}")
        items = get(f"/api/sprint/{n}/items?limit=5000")
        check(f"sprint {n} rollup matches list_items", len(items) == populated["item_count"],
              f"rollup={populated['item_count']} list={len(items)}")
        # Velocity: closed points >= 0 and <= total
        v = populated["closed_points"] <= populated["total_points"] and populated["closed_points"] >= 0
        check(f"sprint {n} velocity bounds", v,
              f"{populated['closed_points']}/{populated['total_points']} pts")

    # Negative: scratch sprint with no items rolls up zeros, not NULL/None.
    empties = [s for s in sprints if s.get("item_count") == 0]
    check("empty sprint rolls up zeros not nulls", len(empties) > 0 and all(
        s["open_points"] == 0 and s["closed_points"] == 0 and s["total_points"] == 0 for s in empties),
        f"{len(empties)} empty sprints")

    # Negative: every sprint has a status in the known set.
    bad_status = [s["sprint_number"] for s in sprints if s.get("status") not in
                  {"active", "completed", "planned", "planning", "closed"}]
    check("statuses in known set", not bad_status, f"odd: {bad_status[:5]}")

    # Inline-edit path: partial POST /api/sprint upserts one field, keeps the rest.
    import time
    stamp = str(int(time.time()))[-6:]
    scratch = next((s["sprint_number"] for s in sprints if s["sprint_number"] >= 900
                    and s.get("status") in {"planned", "completed"}), None) or 998
    orig_title = next((s.get("title") for s in sprints if s["sprint_number"] == scratch), None)
    body = json.dumps({"sprint_number": scratch, "title": f"nav-val-{stamp}"}).encode()
    req = urllib.request.Request(
        APP_URL + "/api/sprint", data=body, method="POST",
        headers={"Authorization": f"Bearer {TOK}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        saved = json.loads(r.read())
    check("partial upsert returns sprint", saved.get("title") == f"nav-val-{stamp}",
          f"scratch sprint {scratch}")
    after = get(f"/api/sprint/{scratch}")
    check("upsert persisted + other fields intact", after.get("title") == f"nav-val-{stamp}"
          and "status" in after, f"title={after.get('title')!r} status={after.get('status')!r}")
    if orig_title:  # leave no trace
        try:
            req = urllib.request.Request(
                APP_URL + "/api/sprint", data=json.dumps(
                    {"sprint_number": scratch, "title": orig_title}).encode(), method="POST",
                headers={"Authorization": f"Bearer {TOK}", "Content-Type": "application/json"})
            urllib.request.urlopen(req)
        except Exception:
            pass

    # UI: deployed bundle contains the navigator wiring.
    req = urllib.request.Request(APP_URL + "/", headers={"Authorization": f"Bearer {TOK}"})
    html = urllib.request.urlopen(req).read().decode()
    import re
    js = re.search(r'src="(/assets/index-[^"]+\.js)"', html)
    check("bundle path found", js is not None)
    if js:
        req = urllib.request.Request(APP_URL + js.group(1), headers={"Authorization": f"Bearer {TOK}"})
        bundle = urllib.request.urlopen(req).read().decode()
        for marker in ["sprint-list-table", "All sprints", "Pts done / total",
                       "hide empty", "Click to edit", "sortable"]:
            check(f"bundle contains '{marker}'", marker in bundle)

    fails = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} PASS")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
