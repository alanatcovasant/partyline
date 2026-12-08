#!/usr/bin/env python3
"""Post-deploy / local validation for the sprint lifecycle bundle (#64–#67).

Covers:
  #65 positive — GET /sprint/{N}/render?format=marp returns a Marp deck.
  #66 positive — GET /sprint/current resolves an active sprint; goals round-trip
      on a scratch 'planned' sprint (#64).
  #67 positive — contiguous window write accepted (scratch pair).
  #67 negative — end <= start refused with 409; non-contiguous start refused
      with 409 (rolled back, no side effects).

Safe on the live app: scratch sprints use number 996/997 with status 'planned'
and no dates on 997, so uniqueness/window rules cannot touch real sprints.
The destructive activation check is gated behind --destructive because it
briefly flips the live active sprint (it restores it afterwards).

Usage: python3 scripts/validate_sprint_lifecycle.py [profile] [url] [--destructive]
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
DESTRUCTIVE = "--destructive" in sys.argv
PROFILE = ARGS[0] if len(ARGS) > 0 else "dev-eastus2"
URL = (ARGS[1] if len(ARGS) > 1 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
SCRATCH = 996
SCRATCH2 = 997
failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failed
    failed += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def get_token(profile: str) -> str | None:
    try:
        return json.loads(subprocess.run(["databricks", "auth", "token", "-p", profile],
                                        stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                        check=True).stdout)["access_token"]
    except Exception:
        return os.environ.get("PARTYLINE_TOKEN")


def req(method: str, path: str, token: str | None, body=None):
    url = f"{URL}/{path.lstrip('/')}"
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    if token:
        r.add_header("Authorization", f"Bearer {token}")
    if data:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, {"_raw": raw.decode(errors="replace")}
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {"error": str(e)}


def main() -> int:
    token = get_token(PROFILE)

    # --- #65: marp close deck -------------------------------------------------
    st, deck = req("GET", "/api/sprint/19/render?format=marp", token)
    raw = deck.get("_raw", "")
    check("marp render returns 200", st == 200, f"status={st}")
    check("marp deck has front-matter + slides",
          raw.startswith("---") and "marp: true" in raw and "Velocity vs plan" in raw,
          f"{len(raw)} bytes")

    st, md = req("GET", "/api/sprint/19/render", token)
    check("default render still returns tracking markdown",
          st == 200 and "marp: true" not in md.get("_raw", ""), f"status={st}")

    # --- #66/#67: current sprint resolves ------------------------------------
    st, cur = req("GET", "/api/sprint/current", token)
    check("current sprint resolves and is active",
          st == 200 and cur.get("status") == "active",
          f"sprint={cur.get('sprint_number')} status={cur.get('status')}")

    # --- #64: goals round-trip on a scratch planned sprint --------------------
    goals = [{"id": "g1", "title": "validation-scratch", "status": "planned",
              "owner": "validator", "linked_issues": [1]}]
    st, _ = req("POST", "/api/sprint", token, {
        "sprint_number": SCRATCH2, "title": "Sprint 997 (validation scratch)",
        "status": "planned", "goals": goals})
    st2, sp = req("GET", f"/api/sprint/{SCRATCH2}", token)
    got = sp.get("goals") or []
    check("goals set + read back on scratch sprint",
          st == 200 and st2 == 200 and any(g.get("title") == "validation-scratch" for g in got),
          f"{len(got)} goals")
    check("scratch sprint stays planned (does not hijack active)",
          sp.get("status") == "planned", f"status={sp.get('status')}")

    # --- #67 negative: end <= start refused ------------------------------------
    st, r = req("POST", "/api/sprint", token, {
        "sprint_number": SCRATCH, "title": "Sprint 996 (validation scratch)",
        "status": "planned",
        "start_date": "2030-01-10T00:00:00Z", "end_date": "2030-01-01T00:00:00Z"})
    check("end <= start refused with 409", st == 409, f"status={st} {r.get('detail', '')[:60]}")

    # --- #67 positive+negative: contiguity on the scratch pair ------------------
    # prev(996) = scratch 880 (end null) → a first start write back-fills 880's
    # end and succeeds; a second, different start must then 409.
    st, r = req("POST", "/api/sprint", token, {
        "sprint_number": SCRATCH, "title": "Sprint 996 (validation scratch)",
        "status": "planned", "start_date": "2030-02-01T00:00:00Z"})
    check("contiguous write (backfills open prev end) accepted",
          st == 200 and r.get("start_date") is not None, f"status={st}")
    st, r = req("POST", "/api/sprint", token, {
        "sprint_number": SCRATCH, "title": "Sprint 996 (validation scratch)",
        "status": "planned", "start_date": "1999-01-01T00:00:00Z"})
    check("non-contiguous start refused with 409", st == 409,
          f"status={st} {r.get('detail', '')[:70]}")

    # --- destructive opt-in: activation uniqueness ------------------------------
    if DESTRUCTIVE:
        st, cur0 = req("GET", "/api/sprint/current", token)
        real_active = cur0.get("sprint_number")
        st, _ = req("POST", "/api/sprint", token, {
            "sprint_number": SCRATCH2, "title": "Sprint 997 (validation scratch)",
            "status": "active"})
        st2, cur2 = req("GET", "/api/sprint/current", token)
        ok_flip = st == 200 and cur2.get("sprint_number") == SCRATCH2
        # restore
        st3, sp0 = req("GET", f"/api/sprint/{real_active}", token)
        req("POST", "/api/sprint", token, {
            "sprint_number": real_active, "title": sp0.get("title") or f"Sprint {real_active}",
            "theme": sp0.get("theme"), "start_date": sp0.get("start_date"),
            "end_date": sp0.get("end_date"), "status": "active",
            "capacity_days": sp0.get("capacity_days"), "goals": sp0.get("goals") or [],
            "metadata": sp0.get("metadata") or {}})
        st4, cur3 = req("GET", "/api/sprint/current", token)
        ok_restore = cur3.get("sprint_number") == real_active and cur3.get("status") == "active"
        check("activation flips current sprint (destructive)", ok_flip)
        check("re-activation restores real sprint", ok_restore,
              f"restored={cur3.get('sprint_number')}")

    print()
    print("FAILED" if failed else "ALL PASSED", f"({failed} failures)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
