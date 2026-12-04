"""Canonical GitHub repository identity and sprint-item merge helpers.

GitHub owner/repo names are case-insensitive, and repositories can move between orgs.
Sprint rows must key on one spelling or the same issue materializes twice under two
repo strings. Keep this dependency-free so it can be shared by the write path, schema
migration, tests, and validation scripts.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Iterable

# GitHub repository moves observed in the fleet. Keys are lowercase lookup spellings;
# values are the current canonical GitHub spelling used by the sprint ledger.
_REPO_MOVES = {
    "alanatcovasant/aura": "covasant/Aura",
    "covasant/aura": "covasant/Aura",
}

_STAGE_RANK = {
    "1e": 0,
    "1d": 1,
    "1c": 2,
    "1b": 3,
    "1a": 4,
    "2b": 5,
    "2": 6,
}

_ORIGIN_RANK = {
    "touched": 0,
    "spillover": 1,
    "committed": 2,
}


def stage_rank(stage: str) -> int:
    """Workflow rank for a sprint stage (higher = further along). Unknown == 1d."""
    return _STAGE_RANK.get(stage, _STAGE_RANK["1d"])


def canonical_repo(repo: str) -> str:
    """Return the canonical storage spelling for a GitHub repo.

    The fallback canonical form is lowercase ``owner/repo``. Known org moves are folded
    onto the current org's canonical GitHub spelling, so ``alanatcovasant/Aura``,
    ``covasant/aura``, and ``covasant/Aura`` are the same ledger identity: ``covasant/Aura``.
    """
    key = repo.strip().lower()
    return _REPO_MOVES.get(key, key)


def _json_value(value: Any, default: Any) -> Any:
    if value is None:
        return deepcopy(default)
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return deepcopy(default)
    return deepcopy(value)


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = deepcopy(base)
    for key, value in overlay.items():
        if isinstance(merged.get(key), dict) and isinstance(value, dict):
            merged[key] = _deep_merge(merged[key], value)
        elif value is not None:
            merged[key] = deepcopy(value)
    return merged


def _dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.min.replace(tzinfo=timezone.utc)


def _latest_scalar(rows: list[dict[str, Any]], field: str) -> Any:
    for row in reversed(rows):
        value = row.get(field)
        if value not in (None, ""):
            return value
    return None


def merge_sprint_item_rows(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Merge one logical issue's duplicate sprint-item rows without dropping evidence.

    ``rows`` must all belong to the same ``(sprint_number, canonical_repo, issue_number)``
    group and be ordered oldest-to-newest. The row already carrying the canonical repo
    spelling is preferred as keeper; otherwise the newest row is. Values are then merged
    across the whole group: scalar evidence is the newest non-empty value, points are the
    maximum, PRs are unioned, metadata is deep-merged, and stage/origin use their most
    advanced/most intentional classification.
    """
    ordered = list(rows)
    if not ordered:
        raise ValueError("at least one sprint item row is required")

    canonical = canonical_repo(str(ordered[0].get("repo") or ""))
    exact = [r for r in ordered if str(r.get("repo") or "") == canonical]
    keeper = exact[-1] if exact else ordered[-1]
    merged = dict(keeper)
    merged["repo"] = canonical

    for field in (
        "title",
        "owner",
        "validator_script",
        "latest_result",
        "latest_build_stamp",
        "latest_evidence_url",
    ):
        merged[field] = _latest_scalar(ordered, field)

    points = []
    for row in ordered:
        try:
            points.append(int(row.get("points") or 0))
        except (TypeError, ValueError):
            points.append(0)
    merged["points"] = max(points, default=0)

    merged["stage"] = max(
        (str(r.get("stage") or "") for r in ordered),
        key=lambda s: _STAGE_RANK.get(s, -1),
    )
    merged["origin"] = max(
        (str(r.get("origin") or "") for r in ordered),
        key=lambda s: _ORIGIN_RANK.get(s, -1),
    )

    prs: list[Any] = []
    for row in ordered:
        raw_prs = _json_value(row.get("prs"), [])
        if not isinstance(raw_prs, list):
            continue
        for pr in raw_prs:
            if pr not in prs:
                prs.append(pr)
    try:
        prs = sorted(prs)
    except TypeError:
        pass
    merged["prs"] = prs

    metadata: dict[str, Any] = {}
    for row in ordered:
        raw_metadata = _json_value(row.get("metadata"), {})
        if isinstance(raw_metadata, dict):
            metadata = _deep_merge(metadata, raw_metadata)
    merged["metadata"] = metadata

    first_values = [r.get("first_touched_at") for r in ordered if r.get("first_touched_at")]
    last_values = [r.get("last_touched_at") for r in ordered if r.get("last_touched_at")]
    created_values = [r.get("created_at") for r in ordered if r.get("created_at")]
    if first_values:
        merged["first_touched_at"] = min(first_values, key=_dt)
    if last_values:
        merged["last_touched_at"] = max(last_values, key=_dt)
    if created_values:
        merged["created_at"] = min(created_values, key=_dt)

    return merged


def migrate_sprint_item_repos(conn: Any) -> dict[str, int]:
    """Canonicalize and merge duplicate sprint_items rows using a DB-API connection.

    This is a data migration, not just a spelling update: rows whose repo differs only by
    case or by a known org move are folded into one row per
    ``(sprint_number, canonical_repo, issue_number)``. It is idempotent, runs in one
    transaction, and returns small statistics for deploy logs.
    """
    from psycopg.rows import dict_row

    stats = {"scanned": 0, "groups_changed": 0, "rows_merged": 0, "rows_renamed": 0}
    with conn.transaction():
        cur = conn.cursor(row_factory=dict_row)
        rows = cur.execute(
            """SELECT * FROM sprint_items
               ORDER BY sprint_number, issue_number,
                        last_touched_at NULLS FIRST, updated_at NULLS FIRST, created_at NULLS FIRST, id"""
        ).fetchall()
        stats["scanned"] = len(rows)

        groups: dict[tuple[Any, str, Any], list[dict[str, Any]]] = {}
        for row in rows:
            key = (row["sprint_number"], canonical_repo(row["repo"]), row["issue_number"])
            groups.setdefault(key, []).append(dict(row))

        for (_sprint, canonical, _issue), group in groups.items():
            needs_merge = len(group) > 1
            needs_rename = any(row["repo"] != canonical for row in group)
            if not needs_merge and not needs_rename:
                continue

            merged = merge_sprint_item_rows(group)
            keeper_id = merged["id"]
            keeper_before = next(row for row in group if row["id"] == keeper_id)
            cur.execute(
                """UPDATE sprint_items
                   SET repo = %s,
                       title = %s,
                       origin = %s,
                       stage = %s,
                       points = %s,
                       owner = %s,
                       validator_script = %s,
                       latest_result = %s,
                       latest_build_stamp = %s,
                       latest_evidence_url = %s,
                       prs = %s,
                       metadata = %s,
                       first_touched_at = %s,
                       last_touched_at = %s,
                       created_at = %s,
                       updated_at = now()
                   WHERE id = %s""",
                (
                    canonical,
                    merged.get("title"),
                    merged.get("origin"),
                    merged.get("stage"),
                    merged.get("points"),
                    merged.get("owner"),
                    merged.get("validator_script"),
                    merged.get("latest_result"),
                    merged.get("latest_build_stamp"),
                    merged.get("latest_evidence_url"),
                    json.dumps(merged.get("prs") or []),
                    json.dumps(merged.get("metadata") or {}),
                    merged.get("first_touched_at"),
                    merged.get("last_touched_at"),
                    merged.get("created_at"),
                    keeper_id,
                ),
            )
            for row in group:
                if row["id"] != keeper_id:
                    cur.execute("DELETE FROM sprint_items WHERE id = %s", (row["id"],))

            stats["groups_changed"] += 1
            stats["rows_merged"] += max(0, len(group) - 1)
            stats["rows_renamed"] += 1 if keeper_before["repo"] != canonical else 0

    return stats
