"""Sprint tracking commands; stdlib only, shared across coding-agent vendors."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HEADING_RE = re.compile(r"^#{2,3}\s+(\d[a-e]?)\.")
ROW_RE = re.compile(r"^\|\s*\[#(\d+)\]\((https://github\.com/([^/]+/[^/]+)/issues/\d+)\)")


def _request_raw(method: str, base: str, path: str, body: dict | None = None) -> tuple[int, bytes, str]:
    from . import cli

    url = base.rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    token = os.getenv("PARTYLINE_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=cli._HTTP_TIMEOUT) as resp:
            content_type = resp.headers.get_content_type()
            return resp.status, resp.read(), content_type
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        sys.exit(f"partyline: {cli._explain_http_error(e.code, raw)}")
    except (urllib.error.URLError, TimeoutError) as e:
        reason = getattr(e, "reason", e)
        sys.exit(f"Connection failed: {reason}")


def parse_tracker_markdown(path: Path, sprint_number: int, default_repo: str = "covasant/Aura") -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    current_stage = None
    items: list[dict[str, Any]] = []

    for line in text.splitlines():
        hm = HEADING_RE.match(line)
        if hm:
            current_stage = hm.group(1)
            continue
        rm = ROW_RE.match(line)
        if rm and current_stage:
            issue_num = int(rm.group(1))
            repo = rm.group(3) or default_repo
            parts = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
            title = parts[1] if len(parts) > 1 else ""
            owner = parts[2] if len(parts) > 2 else "Unassigned"
            pts_str = parts[3] if len(parts) > 3 else "0"
            pts = int(pts_str) if pts_str.isdigit() else 0
            evidence = parts[5] if len(parts) > 5 else ""

            origin = "committed"
            evidence_lower = evidence.lower()
            if "carried" in evidence_lower or "sprint 17" in evidence_lower:
                origin = "spillover"
            if "no ledger row" in evidence_lower or "added, worked in the sprint" in evidence_lower:
                origin = "touched"

            # Parse PR references from evidence string if present
            prs = [int(p) for p in re.findall(r"PRs?:\s*#(\d+)|PR\s*#(\d+)", evidence) for p in p if p]

            # Parse validator script if present
            vm = re.search(r"scripts/validate/([0-9a-zA-Z_]+)\.py", evidence)
            validator_script = f"scripts/validate/{vm.group(1)}.py" if vm else None

            # Parse build stamp if present
            bm = re.search(r"build\.[0-9]{8}\.[0-9]{4}\.[0-9a-f]+|build\s*([0-9]{4})", evidence)
            build_stamp = bm.group(0) if bm else None

            latest_res = "PASS" if "PASS" in evidence else ("FAIL" if "FAIL" in evidence else None)

            items.append({
                "issue_number": issue_num,
                "repo": repo,
                "title": title,
                "origin": origin,
                "stage": current_stage,
                "points": pts,
                "owner": owner,
                "validator_script": validator_script,
                "latest_result": latest_res,
                "latest_build_stamp": build_stamp,
                "latest_evidence_url": None,
                "prs": prs,
                "metadata": {"raw_evidence": evidence[:2000]},
            })

    title_match = re.search(r'title:\s*"([^"]+)"', text)
    title = title_match.group(1) if title_match else f"Sprint {sprint_number}"

    return {
        "sprint_number": sprint_number,
        "title": title,
        "items": items,
    }


def _print_sprint(res: dict) -> None:
    """Pretty-print a sprint object's key properties."""
    sp = res.get("sprint") if isinstance(res.get("sprint"), dict) else res
    if not isinstance(sp, dict):
        print(json.dumps(res, indent=2))
        return
    print(f"Sprint {sp.get('sprint_number')}: {sp.get('title')}")
    if sp.get("theme"):
        print(f"  Theme: {sp['theme']}")
    if sp.get("status"):
        print(f"  Status: {sp['status']}")
    if sp.get("start_date"):
        print(f"  Start: {sp['start_date']}")
    if sp.get("end_date"):
        print(f"  End: {sp['end_date']}")
    if sp.get("capacity_days") is not None:
        print(f"  Capacity: {sp['capacity_days']} days")
    goals = sp.get("goals") or []
    if goals:
        print("  Goals:")
        for g in goals:
            if isinstance(g, dict):
                title = g.get("title") or g.get("name") or str(g)
                owner = g.get("owner")
                issues = g.get("linked_issues") or []
                line = f"    - {title}"
                if owner:
                    line += f" (owner: {owner})"
                if issues:
                    line += f" [issues: {', '.join('#'+str(n) for n in issues)}]"
                print(line)
            else:
                print(f"    - {g}")
    if sp.get("metadata"):
        print(f"  Metadata: {json.dumps(sp['metadata'])}")


def _gh_snapshot(gh, repo: str, num: int) -> dict | None:
    """One issue's GitHub state for a github-sync snapshot."""
    rc, out, err = gh.run(["issue", "view", str(num), "-R", repo,
                           "--json", "number,state,labels,assignees,title"])
    if rc != 0:
        print(f"partyline: gh issue view {repo}#{num} failed: {err.strip() or out.strip()}", file=sys.stderr)
        return None
    try:
        i = json.loads(out)
    except ValueError:
        return None
    labels = [lb["name"] for lb in i.get("labels") or []]
    pts = next((int(m.group(1)) for lb in labels if (m := re.match(r"sp-(\d+)$", lb))), None)
    return {
        "repo": repo,
        "issue_number": num,
        "gh_state": (i.get("state") or "").lower(),
        "assignees": [a["login"] for a in i.get("assignees") or []],
        "labels": labels,
        "merged_prs": _merged_prs(gh, repo, num),
        "points": pts,
    }


def _merged_prs(gh, repo: str, num: int) -> list[int]:
    rc, out, _ = gh.run(["api", f"repos/{repo}/issues/{num}/timeline", "-f", "per_page=100"])
    if rc != 0:
        return []
    try:
        events = json.loads(out)
    except ValueError:
        return []
    prs = set()
    for e in events:
        src = (e.get("source") or {}).get("issue") or {}
        pr = src.get("pull_request") or {}
        if e.get("event") == "cross-referenced" and pr.get("merged_at") and isinstance(src.get("number"), int):
            prs.add(src["number"])
    return sorted(prs)


SPRINT_LABEL_RE = re.compile(r"^sprint-(\d+)$")


def plan_label_sync(board_nums: set[int] | list[int], issue_labels: dict[int, set],
                    target_label: str) -> dict:
    """GitHub-side reconcile plan for one repo's ``sprint-<n>`` label.

    ``issue_labels`` is ``{issue_number: {label names}}`` for every issue in the
    repo (one ``gh issue list --json number,labels`` sweep). A board item should
    carry exactly the target label: it goes on ``add`` where absent, and any
    ``sprint-<other>`` labels still attached go on ``strip`` — leftovers from a
    previous sprint's assignment. ``sprint-<n>``-labeled issues that are not on
    the board are ``orphans`` (labeled at planning, never enrolled) — reported,
    never touched. Board numbers absent from the repo listing are ``missing``.
    """
    board = set(board_nums)
    plan = {"add": [], "strip": {}, "orphans": [], "missing": []}
    for n in sorted(board):
        labels = issue_labels.get(n)
        if labels is None:
            plan["missing"].append(n)
            continue
        if target_label not in labels:
            plan["add"].append(n)
        stale = sorted(l for l in labels if SPRINT_LABEL_RE.fullmatch(l) and l != target_label)
        if stale:
            plan["strip"][n] = stale
    plan["orphans"] = sorted(n for n, ls in issue_labels.items()
                             if target_label in ls and n not in board)
    return plan


def _sprint_body(cur: dict, **overrides) -> dict:
    """Build a POST /api/sprint upsert body preserving the existing sprint's fields."""
    body = {
        "sprint_number": cur["sprint_number"],
        "title": cur.get("title") or f"Sprint {cur['sprint_number']}",
        "theme": cur.get("theme"),
        "start_date": cur.get("start_date"),
        "end_date": cur.get("end_date"),
        "status": cur.get("status") or "active",
        "capacity_days": cur.get("capacity_days"),
        "goals": cur.get("goals") or [],
        "metadata": cur.get("metadata") or {},
    }
    body.update(overrides)
    return body


def command(args: argparse.Namespace) -> None:
    from . import cli

    base_url = args.url

    if args.action == "activate":
        cur = cli._request("GET", base_url, f"/api/sprint/{args.sprint}")
        res = cli._request("POST", base_url, "/api/sprint", _sprint_body(cur, status="active"))
        _print_sprint(res)
        return

    if args.action == "close":
        # Freezes the closeout snapshot (Say/Do, origins, closure quality) (#27).
        res = cli._request("POST", base_url, f"/api/sprint/{args.sprint}/close")
        print(json.dumps(res, indent=2, default=str))
        return

    if args.action == "create":
        body = {
            "sprint_number": args.sprint, "title": args.title or f"Sprint {args.sprint}",
            "theme": args.theme, "start_date": args.start, "end_date": args.end,
            "status": args.status, "capacity_days": args.capacity,
            "target_points": args.target_points, "default_repo": args.repo,
            "repos": [args.repo] if args.repo else [],
        }
        res = cli._request("POST", base_url, "/api/sprint", body)
        _print_sprint(res)
        return

    if args.action == "goal":
        sprint_num = args.sprint
        if not sprint_num:
            sprint_num = cli._request("GET", base_url, "/api/sprint/current")["sprint_number"]
        if args.goal_action == "add":
            body = {
                "id": args.id, "title": args.title, "owner": args.owner,
                "status": "planned",
                "linked_issues": [int(x) for x in (args.issues or "").split(",") if x.strip()],
            }
            res = cli._request("POST", base_url, f"/api/sprint/{sprint_num}/goals", body)
        else:  # update
            body = {}
            if args.status:
                body["status"] = args.status
            if args.note:
                body["outcome_note"] = args.note
            if args.issues:
                body["linked_issues"] = [int(x) for x in args.issues.split(",") if x.strip()]
            res = cli._request("PATCH", base_url, f"/api/sprint/{sprint_num}/goals/{args.id}", body)
        print(json.dumps(res, indent=2, default=str))
        return

    if args.action == "rollover":
        body = {"to_sprint": args.to_sprint, "close_source": args.close_source,
                "activate": not args.no_activate, "title": args.title, "theme": args.theme}
        res = cli._request("POST", base_url, f"/api/sprint/{args.sprint}/rollover", body)
        print(json.dumps(res, indent=2, default=str))
        return

    if args.action == "retro":
        sprint_num = args.sprint
        if not sprint_num:
            sprint_num = cli._request("GET", base_url, "/api/sprint/current")["sprint_number"]
        if args.set:
            res = cli._request("POST", base_url, f"/api/sprint/{sprint_num}/retro",
                               json.loads(args.set))
        else:
            res = cli._request("GET", base_url, f"/api/sprint/{sprint_num}/retro")
        print(json.dumps(res, indent=2, default=str))
        return

    if args.action == "goals":
        sprint_num = args.sprint
        if not sprint_num:
            current = cli._request("GET", base_url, "/api/sprint/current")
            sprint_num = current["sprint_number"]
        cur = cli._request("GET", base_url, f"/api/sprint/{sprint_num}")
        if args.file:
            goals = json.loads(Path(args.file).read_text(encoding="utf-8"))
            if not isinstance(goals, list):
                sys.exit("partyline: goals file must contain a JSON list of goal objects")
            res = cli._request("POST", base_url, "/api/sprint", _sprint_body(cur, goals=goals))
            print(f"Set {len(goals)} goal(s) on sprint {sprint_num}.")
            _print_sprint(res)
        else:
            _print_sprint(cur)
        return

    if args.action == "current":
        res = cli._request("GET", base_url, "/api/sprint/current")
        _print_sprint(res)
        return

    if args.action == "list":
        res = cli._request("GET", base_url, "/api/sprints")
        print(json.dumps(res, indent=2))
        return

    if args.action == "show":
        sprint_num = args.sprint
        if not sprint_num:
            current = cli._request("GET", base_url, "/api/sprint/current")
            sprint_num = current["sprint_number"]
        res = cli._request("GET", base_url, f"/api/sprint/{sprint_num}")
        _print_sprint(res)
        return

    if args.action == "summary":
        sprint_num = args.sprint
        if not sprint_num:
            current = cli._request("GET", base_url, "/api/sprint/current")
            sprint_num = current["sprint_number"]
        res = cli._request("GET", base_url, f"/api/sprint/{sprint_num}/summary")
        print(json.dumps(res, indent=2))
        return

    if args.action == "items":
        sprint_num = args.sprint
        if not sprint_num:
            current = cli._request("GET", base_url, "/api/sprint/current")
            sprint_num = current["sprint_number"]

        params: dict[str, str] = {}
        if args.stage:
            params["stage"] = args.stage
        if args.origin:
            params["origin"] = args.origin
        if args.owner:
            params["owner"] = args.owner
        if args.limit:
            params["limit"] = str(args.limit)

        q = ("?" + urllib.parse.urlencode(params)) if params else ""
        res = cli._request("GET", base_url, f"/api/sprint/{sprint_num}/items{q}")
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Sprint {sprint_num} Items ({len(res)} total):")
            print(f"{'Issue':<10} {'Stage':<6} {'Origin':<11} {'Owner':<18} {'Pts':<4} {'Title'}")
            print("-" * 80)
            for it in res:
                title = (it.get("title") or "")[:35]
                print(f"#{it['issue_number']:<9} {it['stage']:<6} {it['origin']:<11} {(it.get('owner') or 'Unassigned')[:17]:<18} {it.get('points', 0):<4} {title}")
        return

    if args.action == "record-event":
        sprint_num = args.sprint
        if not sprint_num:
            current = cli._request("GET", base_url, "/api/sprint/current")
            sprint_num = current["sprint_number"]

        agent = args.agent_id or cli.resolve_agent_id()
        payload = {}
        if args.payload:
            try:
                payload = json.loads(args.payload)
            except json.JSONDecodeError:
                payload = {"note": args.payload}

        body = {
            "issue_number": args.issue,
            "repo": args.repo or "covasant/Aura",
            "event_type": args.type,
            "agent_id": agent,
            "pr_number": args.pr,
            "commit_sha": args.sha,
            "deploy_target": args.target,
            "build_stamp": args.build,
            "validation_command": args.validator,
            "result": args.result,
            "evidence_url": args.evidence_url,
            "idempotency_key": args.idempotency_key,
            "payload": payload,
        }
        res = cli._request("POST", base_url, f"/api/sprint/{sprint_num}/events", body)
        print(json.dumps(res, indent=2))
        return

    if args.action == "seed":
        p = Path(args.path)
        if not p.is_file():
            sys.exit(f"partyline: seed file not found: {p}")

        if p.suffix.lower() in (".md", ".markdown"):
            batch = parse_tracker_markdown(p, args.sprint, default_repo=args.repo or "covasant/Aura")
            if args.title:
                batch["title"] = args.title
        else:
            batch = json.loads(p.read_text(encoding="utf-8"))

        res = cli._request("POST", base_url, f"/api/sprint/{args.sprint}/seed", batch)
        print(json.dumps(res, indent=2))
        return

    if args.action == "render":
        sprint_num = args.sprint
        if not sprint_num:
            current = cli._request("GET", base_url, "/api/sprint/current")
            sprint_num = current["sprint_number"]

        repo = args.repo or "covasant/Aura"
        path = f"/api/sprint/{sprint_num}/render?{urllib.parse.urlencode({'repo': repo, 'format': args.format})}"
        _, content_bytes, _ = _request_raw("GET", base_url, path)
        content = content_bytes.decode("utf-8")

        if args.output:
            out_path = Path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(content, encoding="utf-8")
            print(f"Rendered Sprint {sprint_num} tracking markdown to {out_path} ({len(content)} bytes).")
        else:
            try:
                print(content)
            except BrokenPipeError:
                pass
        return

    if args.action == "refresh":
        # Drain the refresh queue (default) or sweep every board item (--all) by
        # pushing GitHub snapshots through github-sync (#44).
        refs: list[dict] = []
        if args.all:
            sprint_num = args.sprint
            if not sprint_num:
                current = cli._request("GET", base_url, "/api/sprint/current")
                sprint_num = current["sprint_number"]
            items = cli._request("GET", base_url, f"/api/sprint/{sprint_num}/items?limit=5000")
            refs = [{"sprint_number": sprint_num, "repo": i["repo"], "issue_number": i["issue_number"]} for i in items]
        else:
            pending = cli._request("GET", base_url, "/api/sprint/refresh-queue?pending=true&limit=5000")
            refs = [p for p in pending if not args.sprint or p["sprint_number"] == args.sprint]
        if not refs:
            print("partyline: nothing to refresh")
            return

        from collections import defaultdict
        from . import ghclaim

        gh = ghclaim.Gh()
        groups: dict[tuple[int, str], list[int]] = defaultdict(list)
        for r in refs:
            groups[(r["sprint_number"], r["repo"])].append(r["issue_number"])

        totals = {"applied": 0, "skipped": 0, "fetched": 0, "fetch_failed": 0, "dead": 0}
        for (snum, repo), nums in groups.items():
            snaps = []
            failed = []
            for n in sorted(set(nums)):
                s = _gh_snapshot(gh, repo, n)
                if s:
                    snaps.append(s)
                else:
                    # Bare repo names can never resolve via gh — server marks dead (#78).
                    failed.append({"repo": repo, "issue_number": n,
                                   "error": "gh fetch failed" + (" (no owner/repo)" if "/" not in repo else "")})
            totals["fetched"] += len(snaps)
            totals["fetch_failed"] += len(failed)
            if snaps or failed:
                res = cli._request("POST", base_url, f"/api/sprint/{snum}/github-sync",
                                   {"items": snaps, "failed": failed})
                totals["applied"] += res.get("applied", 0)
                totals["skipped"] += res.get("skipped", 0)
                totals["dead"] += res.get("dead", 0)
        # Post-drain audit (#49): reconcile each touched sprint so anomalies
        # (PASS-unpromoted, missing stamps/evidence) surface with the run.
        reconcile: dict[int, dict] = {}
        for snum in {k[0] for k in groups}:
            try:
                r = cli._request("POST", base_url, f"/api/sprint/{snum}/reconcile")
                if r.get("anomalies_count"):
                    reconcile[snum] = {"anomalies_count": r["anomalies_count"],
                                       "anomalies": r.get("anomalies", [])[:20]}
            except Exception:
                pass
        print(json.dumps({"refs": len(refs), **totals, "reconcile": reconcile}, indent=2))
        return

    if args.action == "reconcile":
        sprint_num = args.sprint
        if not sprint_num:
            current = cli._request("GET", base_url, "/api/sprint/current")
            sprint_num = current["sprint_number"]

        res = cli._request("POST", base_url, f"/api/sprint/{sprint_num}/reconcile")
        print(json.dumps(res, indent=2))
        return

    if args.action == "sync-labels":
        # Converge GitHub `sprint-<n>` labels with the sprint board. Read-only
        # unless --apply; labels are planning-time metadata the ledger never
        # writes, so they drift (added on rollover/seed, stale after carry-over).
        sprint_num = args.sprint
        if not sprint_num:
            current = cli._request("GET", base_url, "/api/sprint/current")
            sprint_num = current["sprint_number"]
        target = f"sprint-{sprint_num}"
        items = cli._request("GET", base_url, f"/api/sprint/{sprint_num}/items?limit=5000")

        from collections import defaultdict
        from . import ghclaim

        by_repo: dict[str, set[int]] = defaultdict(set)
        skipped_repos: set[str] = set()
        for i in items:
            repo = i.get("repo") or ""
            if "/" not in repo:
                skipped_repos.add(repo or "(none)")
                continue
            by_repo[repo].add(i["issue_number"])
        if args.repo:
            wanted = set(args.repo)
            by_repo = {r: nums for r, nums in by_repo.items() if r in wanted}
            for r in wanted - set(by_repo):
                by_repo[r] = set()  # orphan sweep still meaningful on an empty board

        gh = ghclaim.Gh()
        report: dict[str, Any] = {"sprint": sprint_num, "label": target,
                                  "applied": bool(args.apply), "repos": {},
                                  "errors": [], "skipped_repos": sorted(skipped_repos)}
        for repo in sorted(by_repo):
            board = by_repo[repo]
            rrep: dict[str, Any] = {"board": len(board)}
            rc, out, err = gh.run(["issue", "list", "-R", repo, "--state", "all",
                                   "--limit", "10000", "--json", "number,labels"])
            issues = json.loads(out) if rc == 0 else None
            if issues is None:
                rrep["error"] = (err or out).strip()
                report["errors"].append(f"{repo}: issue list failed: {rrep['error']}")
                report["repos"][repo] = rrep
                continue
            issue_labels = {i["number"]: {l["name"] for l in i.get("labels") or []} for i in issues}
            plan = plan_label_sync(board, issue_labels, target)
            rrep.update(plan)

            if args.apply:
                edits: dict[int, dict[str, list[str]]] = defaultdict(lambda: {"add": [], "remove": []})
                for n in plan["add"]:
                    edits[n]["add"].append(target)
                if args.strip_stale:
                    for n, stales in plan["strip"].items():
                        edits[n]["remove"] += stales
                if args.remove_orphans:
                    for n in plan["orphans"]:
                        edits[n]["remove"].append(target)
                if edits and target not in {n for ls in issue_labels.values() for n in ls}:
                    rc, _, err = gh.run(["label", "create", target, "-R", repo, "--color", "1D76DB",
                                         "--description", f"Sprint {sprint_num} work item (partyline board)"])
                    if rc != 0 and "already exists" not in err.lower():
                        report["errors"].append(f"{repo}: label create failed: {err.strip()}")
                        report["repos"][repo] = rrep
                        continue
                applied = failed = 0
                for n, e in sorted(edits.items()):
                    cmd = ["issue", "edit", str(n), "-R", repo]
                    for l in e["add"]:
                        cmd += ["--add-label", l]
                    for l in e["remove"]:
                        cmd += ["--remove-label", l]
                    rc, out, err = gh.run(cmd)
                    if rc == 0:
                        applied += 1
                    else:
                        failed += 1
                        report["errors"].append(f"{repo}#{n}: edit failed: {err.strip() or out.strip()}")
                rrep["edits_applied"] = applied
                rrep["edits_failed"] = failed

            report["repos"][repo] = rrep

        if args.json:
            print(json.dumps(report, indent=2))
        else:
            mode = "APPLIED" if args.apply else "DRY-RUN (pass --apply to write)"
            print(f"sprint-{sprint_num} label sync — {mode}")
            for repo, r in report["repos"].items():
                print(f"\n{repo}  (board: {r['board']})")
                if "error" in r:
                    print(f"  ERROR: {r['error']}")
                    continue
                print(f"  add {target}:        {len(r['add'])}" + (f"  -> {r['add'][:20]}..." if len(r['add']) > 20 else f"  -> {r['add']}" if r['add'] else ""))
                if r["strip"]:
                    verb = "stripped" if (args.apply and args.strip_stale) else "stale sprint labels (--strip-stale to remove)"
                    print(f"  {verb}: {len(r['strip'])} items")
                print(f"  orphans (labeled, not on board): {r['orphans']}")
                if r["missing"]:
                    print(f"  board items not found in repo: {r['missing']}")
                if args.apply:
                    print(f"  edits applied: {r.get('edits_applied', 0)}, failed: {r.get('edits_failed', 0)}")
            if report["skipped_repos"]:
                print(f"\nskipped repos (no owner/ prefix): {report['skipped_repos']}")
            if report["errors"]:
                print(f"\nERRORS: {len(report['errors'])}")
                for e in report["errors"][:20]:
                    print(f"  {e}")
        if report["errors"]:
            sys.exit(1)
        return


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("sprint", help="Sprint operational tracking (events, items, rollups, markdown)")
    sp = p.add_subparsers(dest="action", required=True)

    # current
    sp.add_parser("current", help="Show current active sprint")

    # activate
    s_act = sp.add_parser("activate", help="Activate a sprint (completes any other active sprint)")
    s_act.add_argument("sprint", type=int, help="Sprint number to activate")

    # close
    s_close = sp.add_parser("close", help="Close a sprint — freezes the closeout snapshot (#27)")
    s_close.add_argument("sprint", type=int, help="Sprint number to close")

    # create
    s_create = sp.add_parser("create", help="Create/update sprint metadata, theme, repos (#27)")
    s_create.add_argument("sprint", type=int, help="Sprint number")
    s_create.add_argument("--title", help="Sprint title")
    s_create.add_argument("--theme", help="One-line narrative focus")
    s_create.add_argument("--start", help="Start datetime (ISO)")
    s_create.add_argument("--end", help="End datetime (ISO)")
    s_create.add_argument("--status", default="planned", help="planned|active|completed")
    s_create.add_argument("--capacity", type=float, help="Capacity days")
    s_create.add_argument("--target-points", type=int, help="Planned point target")
    s_create.add_argument("--repo", help="Primary repo (owner/name) in scope")

    # goal add/update
    s_goal = sp.add_parser("goal", help="Add or update a sprint goal (#27)")
    gsub = s_goal.add_subparsers(dest="goal_action", required=True)
    ga = gsub.add_parser("add", help="Add a goal")
    ga.add_argument("--sprint", type=int, help="Sprint number (default: current)")
    ga.add_argument("--id", help="Goal id (default: gN)")
    ga.add_argument("--title", required=True)
    ga.add_argument("--owner")
    ga.add_argument("--issues", help="Comma-separated issue numbers to link")
    gu = gsub.add_parser("update", help="Update a goal by id")
    gu.add_argument("id", help="Goal id")
    gu.add_argument("--sprint", type=int, help="Sprint number (default: current)")
    gu.add_argument("--status", help="planned|in_progress|at_risk|achieved|partial|missed|deferred")
    gu.add_argument("--note", help="Outcome note")
    gu.add_argument("--issues", help="Comma-separated issue numbers to link")

    # rollover
    s_ro = sp.add_parser("rollover", help="Carry open items to another sprint as spillover (#27)")
    s_ro.add_argument("sprint", type=int, help="Source sprint")
    s_ro.add_argument("to_sprint", type=int, help="Target sprint")
    s_ro.add_argument("--close-source", action="store_true", help="Close the source sprint")
    s_ro.add_argument("--no-activate", action="store_true", help="Don't activate the target")
    s_ro.add_argument("--title", help="Target sprint title")
    s_ro.add_argument("--theme", help="Target sprint theme")

    # retro
    s_retro = sp.add_parser("retro", help="Show or update the retro record + derived metrics (#27)")
    s_retro.add_argument("--sprint", type=int, help="Sprint number (default: current)")
    s_retro.add_argument("--set", help="JSON to merge into retro {went_well, friction, action_items}")

    # goals
    s_goals = sp.add_parser("goals", help="Show or set sprint goals")
    s_goals.add_argument("--sprint", type=int, help="Sprint number (default: active sprint)")
    s_goals.add_argument("--file", help="JSON file with a list of goal objects to set")

    # list
    sp.add_parser("list", help="List all sprints")

    # show
    s_show = sp.add_parser("show", help="Show sprint details")
    s_show.add_argument("--sprint", type=int, help="Sprint number (default: active sprint)")

    # summary
    s_sum = sp.add_parser("summary", help="Show sprint rollup summary")
    s_sum.add_argument("--sprint", type=int, help="Sprint number (default: active sprint)")

    # items
    s_items = sp.add_parser("items", help="List items in a sprint")
    s_items.add_argument("--sprint", type=int, help="Sprint number (default: active sprint)")
    s_items.add_argument("--stage", help="Filter by stage (1a, 1b, 1c, 1d, 1e, 2, 2b)")
    s_items.add_argument("--origin", help="Filter by origin (committed, spillover, touched)")
    s_items.add_argument("--owner", help="Filter by owner GitHub username or agent")
    s_items.add_argument("--limit", type=int, default=1000, help="Max items to return")
    s_items.add_argument("--json", action="store_true", help="Output raw JSON instead of table")

    # record-event
    s_ev = sp.add_parser("record-event", help="Record a work event for an issue in the sprint")
    s_ev.add_argument("--sprint", type=int, help="Sprint number (default: active sprint)")
    s_ev.add_argument("--issue", type=int, required=True, help="GitHub issue number")
    s_ev.add_argument("--repo", default="covasant/Aura", help="GitHub repo (default: covasant/Aura)")
    s_ev.add_argument("--type", required=True, help="Event type (claimed, pr_opened, pr_merged, deployed, validation_passed, validation_failed, closed, etc.)")
    s_ev.add_argument("--agent-id", dest="agent_id", help="Acting agent id (defaults to local identity)")
    s_ev.add_argument("--pr", type=int, help="Linked PR number")
    s_ev.add_argument("--sha", help="Commit SHA")
    s_ev.add_argument("--build", help="Deployed build stamp (e.g. 1352 or build.20261130...)")
    s_ev.add_argument("--target", help="Deploy target (e.g. dev-eastus2)")
    s_ev.add_argument("--validator", help="Validator command or script path")
    s_ev.add_argument("--result", choices=["PASS", "FAIL", "INCONCLUSIVE"], help="Validation result")
    s_ev.add_argument("--evidence-url", help="GitHub comment URL containing full evidence")
    s_ev.add_argument("--idempotency-key", help="Unique event idempotency key")
    s_ev.add_argument("--payload", help="JSON string of extra context")

    # seed
    s_seed = sp.add_parser("seed", help="Seed sprint items from SPRINT_NN_TRACKING.md or JSON")
    s_seed.add_argument("sprint", type=int, help="Sprint number (e.g. 18)")
    s_seed.add_argument("path", help="Path to markdown or JSON seed file")
    s_seed.add_argument("--title", help="Optional title for the sprint")
    s_seed.add_argument("--repo", default="covasant/Aura", help="Default repository name")

    # render
    s_ren = sp.add_parser("render", help="Render sprint tracking markdown snapshot")
    s_ren.add_argument("--sprint", type=int, help="Sprint number (default: active sprint)")
    s_ren.add_argument("--repo", default="covasant/Aura", help="Repository name")
    s_ren.add_argument("--format", choices=["markdown", "marp"], default="markdown",
                       help="Output format: tracking markdown or Marp close-out deck")
    s_ren.add_argument("--output", "-o", help="Output file path (default: stdout)")

    # refresh
    s_ref = sp.add_parser("refresh", help="Re-sync sprint items from GitHub (drains the refresh queue)")
    s_ref.add_argument("--sprint", type=int, help="Restrict to one sprint (default: all pending refs)")
    s_ref.add_argument("--all", action="store_true", help="Sweep every board item, not just queued refs")

    # reconcile
    s_rec = sp.add_parser("reconcile", help="Audit sprint state against events and build stamps")
    s_rec.add_argument("--sprint", type=int, help="Sprint number (default: active sprint)")

    # sync-labels
    s_lab = sp.add_parser("sync-labels",
                          help="Converge GitHub sprint-N labels with the sprint board (dry-run unless --apply)")
    s_lab.add_argument("--sprint", type=int, help="Sprint number (default: active sprint)")
    s_lab.add_argument("--repo", action="append",
                       help="Restrict to owner/repo; repeatable (default: every repo on the board)")
    s_lab.add_argument("--apply", action="store_true", help="Write the label changes (default: dry-run plan)")
    s_lab.add_argument("--strip-stale", action="store_true",
                       help="With --apply: remove sprint-<other> labels from board items")
    s_lab.add_argument("--remove-orphans", action="store_true",
                       help="With --apply: remove the target label from issues not on the board (default: report only)")
    s_lab.add_argument("--json", action="store_true", help="Output raw JSON instead of the summary")

    p.set_defaults(func=command)
