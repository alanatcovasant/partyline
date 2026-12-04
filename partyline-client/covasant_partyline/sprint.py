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


def command(args: argparse.Namespace) -> None:
    from . import cli

    base_url = args.url

    if args.action == "current":
        res = cli._request("GET", base_url, "/api/sprint/current")
        print(json.dumps(res, indent=2))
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
        print(json.dumps(res, indent=2))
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
        path = f"/api/sprint/{sprint_num}/render?{urllib.parse.urlencode({'repo': repo})}"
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

    if args.action == "reconcile":
        sprint_num = args.sprint
        if not sprint_num:
            current = cli._request("GET", base_url, "/api/sprint/current")
            sprint_num = current["sprint_number"]

        res = cli._request("POST", base_url, f"/api/sprint/{sprint_num}/reconcile")
        print(json.dumps(res, indent=2))
        return

    if args.action == "refresh":
        import subprocess as _sp
        sprint_num = args.sprint
        if not sprint_num:
            current = cli._request("GET", base_url, "/api/sprint/current")
            sprint_num = current["sprint_number"]
        if getattr(args, "issue", None):
            refs = [(args.repo or "covasant/Aura", int(args.issue))]
        else:
            queue = cli._request("GET", base_url, f"/api/sprint/{sprint_num}/refresh-queue?state=pending&limit={int(args.limit)}")
            refs = []
            seen = set()
            for row in queue:
                k = (row["repo"], int(row["issue_number"]))
                if k not in seen:
                    seen.add(k); refs.append(k)
        if not refs:
            print("No pending sprint refresh items.")
            return
        snapshots = []
        errors = []
        for repo, number in refs:
            try:
                r = _sp.run(["gh", "issue", "view", str(number), "--repo", repo,
                             "--json", "number,title,state,assignees,labels,url,closedAt"],
                            capture_output=True, text=True, timeout=30)
                if r.returncode != 0:
                    errors.append(f"{repo}#{number}: {(r.stderr or r.stdout).strip()}")
                    continue
                data = json.loads(r.stdout)
                assignees = [a.get("login") for a in (data.get("assignees") or []) if a.get("login")]
                labels = [l.get("name") for l in (data.get("labels") or []) if l.get("name")]
                merged_prs = []
                try:
                    prr = _sp.run(["gh", "pr", "list", "--repo", repo, "--state", "merged",
                                   "--search", f"#{number} in:body", "--json", "number", "--limit", "20"],
                                  capture_output=True, text=True, timeout=30)
                    if prr.returncode == 0:
                        merged_prs = [p.get("number") for p in json.loads(prr.stdout or "[]") if p.get("number")]
                except Exception:
                    pass
                snapshots.append({
                    "repo": repo,
                    "issue_number": number,
                    "title": data.get("title"),
                    "state": (data.get("state") or "").lower(),
                    "assignees": assignees,
                    "labels": labels,
                    "html_url": data.get("url"),
                    "closed_at": data.get("closedAt"),
                    "merged_prs": merged_prs,
                })
            except Exception as e:
                errors.append(f"{repo}#{number}: {e}")
        if snapshots:
            actor = None
            try:
                actor = cli._resolve_agent_id(None)
            except Exception:
                actor = None
            res = cli._request("POST", base_url, f"/api/sprint/{sprint_num}/github-sync", {"items": snapshots, "source": "cli-refresh", "actor": actor})
            print(json.dumps({"synced": res, "errors": errors}, indent=2))
        else:
            print(json.dumps({"synced": None, "errors": errors}, indent=2))
        return


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("sprint", help="Sprint operational tracking (events, items, rollups, markdown)")
    sp = p.add_subparsers(dest="action", required=True)

    # current
    sp.add_parser("current", help="Show current active sprint")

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
    s_ren.add_argument("--output", "-o", help="Output file path (default: stdout)")

    # reconcile
    s_rec = sp.add_parser("reconcile", help="Audit sprint state against events and build stamps")
    s_rec.add_argument("--sprint", type=int, help="Sprint number (default: active sprint)")

    # refresh (GitHub -> sprint_items via queue/snapshots)
    s_ref = sp.add_parser("refresh", help="Sync queued (or specified) sprint issues from GitHub")
    s_ref.add_argument("--sprint", type=int, help="Sprint number (default: active sprint)")
    s_ref.add_argument("--repo", default="covasant/Aura", help="Repo for --issue (default: covasant/Aura)")
    s_ref.add_argument("--issue", type=int, help="Refresh a single issue instead of the pending queue")
    s_ref.add_argument("--limit", type=int, default=200, help="Max queued items to drain (default: 200)")

    p.set_defaults(func=command)
