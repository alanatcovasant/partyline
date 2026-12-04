"""Event subscriptions and dependency notification engine (#20).

Agents subscribe to domain events (claim releases, build/deploy completions, sprint/VQ
transitions, GitHub issue/PR closures). When an event is emitted — either internally from
Partyline or externally via POST /api/events — matching subscriptions fan out as durable
`notification` messages from `partyline_system` addressed to each subscribed agent.

Because notifications flow through `db.post_message()`, they automatically reuse Postgres
LISTEN/NOTIFY, SSE `/api/stream`, `claude-pl` / `codex-pl` / `omni-pl` idle wake, hooks,
and durable `unread`/`ack` catch-up with zero new transport code.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from . import targets

log = logging.getLogger("partyline.events")

SYSTEM_AGENT_ID = "partyline_system"
_EVENT_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_MAX_TTL_SECONDS = 7 * 24 * 3600  # 7 days
_DEFAULT_TTL_SECONDS = 24 * 3600  # 24 hours
_ISSUE_NUM_RE = re.compile(r"#(\d+)$")

_EVENT_COLS = "id, event_type, source, idempotency_key, repo, target, attributes, created_at"
_SUB_COLS = (
    "id, agent_id, event_type, filter, once, notify_self, note, "
    "status, fire_count, expires_at, created_at, last_fired_at"
)


class SubscriptionCreate(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    event_type: str = Field(min_length=1, max_length=128)
    filter: dict[str, Any] = Field(default_factory=dict)
    once: bool = True
    notify_self: bool = False
    ttl_seconds: int = Field(default=_DEFAULT_TTL_SECONDS, ge=10, le=_MAX_TTL_SECONDS)
    note: str | None = Field(default=None, max_length=1000)
    check_satisfied: bool = True

    @field_validator("event_type", mode="before")
    @classmethod
    def _norm_event_type(cls, v: Any) -> str:
        s = str(v).strip().lower()
        if not _EVENT_TYPE_RE.match(s):
            raise ValueError("event_type must match ^[a-z0-9][a-z0-9._:-]{0,127}$")
        return s

    @field_validator("agent_id", mode="before")
    @classmethod
    def _strip_agent(cls, v: Any) -> str:
        return str(v).strip()


class EventEmit(BaseModel):
    event_type: str = Field(min_length=1, max_length=128)
    source: str = Field(default="external", min_length=1, max_length=200)
    repo: str | None = Field(default=None, max_length=200)
    target: str | None = Field(default=None, max_length=2000)
    attributes: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, max_length=256)

    @field_validator("event_type", mode="before")
    @classmethod
    def _norm_event_type(cls, v: Any) -> str:
        s = str(v).strip().lower()
        if not _EVENT_TYPE_RE.match(s):
            raise ValueError("event_type must match ^[a-z0-9][a-z0-9._:-]{0,127}$")
        return s


# --------------------------------------------------------------------------- #
# Pure matching helpers (unit-testable without Postgres)
# --------------------------------------------------------------------------- #


def _norm_issue_num(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    s = str(val).strip()
    if s.isdigit():
        return int(s)
    m = _ISSUE_NUM_RE.search(s)
    return int(m.group(1)) if m else None


def _norm_str(val: Any) -> str:
    return str(val).strip().lower()


def targets_overlap(a: str, b: str) -> bool:
    """True when two claim targets match or overlap on a real `/` path boundary.

    Mirrors `_find_conflict` in `db.py` (with case-insensitive matching for `issue:`/`pr:`
    work-item URIs and the `src:owner/repo` prefix).
    """
    a_s, b_s = a.strip(), b.strip()
    if not a_s or not b_s:
        return False
    if targets.is_work_item(a_s) or targets.is_work_item(b_s):
        return a_s.lower() == b_s.lower()
    if targets.is_source_ref(a_s) and targets.is_source_ref(b_s):
        # Lowercase only the src:owner/repo prefix; preserve relpath case.
        def _split_src(s: str) -> str:
            scheme, _, rest = s.partition(":")
            parts = rest.split("/")
            head = "/".join(parts[:2]).lower()
            tail = "/".join(parts[2:])
            return f"{scheme.lower()}:{head}" + (f"/{tail}" if tail else "")

        a_s, b_s = _split_src(a_s), _split_src(b_s)
    a_s = a_s.rstrip("/") or "/"
    b_s = b_s.rstrip("/") or "/"
    return a_s == b_s or a_s.startswith(b_s + "/") or b_s.startswith(a_s + "/")


def _value_matches(expected: Any, actual: Any) -> bool:
    if actual is None:
        return False
    if isinstance(actual, list):
        return any(_value_matches(expected, item) for item in actual)
    if isinstance(expected, bool) or isinstance(actual, bool):
        return bool(expected) == bool(actual)
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return expected == actual
    return _norm_str(expected) == _norm_str(actual)


def matches_filter(
    event_type: str,
    event_repo: str | None,
    event_target: str | None,
    event_attrs: dict[str, Any] | None,
    sub_filter: dict[str, Any] | None,
) -> bool:
    """Return True if an event satisfies every key/value constraint in `sub_filter`."""
    if not sub_filter:
        return True
    attrs = event_attrs or {}
    is_claim_ev = event_type.startswith("claim.")

    for key, expected in sub_filter.items():
        if expected is None or expected == "":
            continue
        k = key.strip().lower()

        if k == "repo":
            ev_repo = event_repo or attrs.get("repo")
            if not _value_matches(expected, ev_repo):
                return False
            continue

        if k in ("target", "resource_path"):
            ev_target = event_target or attrs.get("target") or attrs.get("resource_path")
            if not ev_target:
                return False
            if is_claim_ev:
                if not targets_overlap(str(expected), str(ev_target)):
                    return False
            elif not _value_matches(expected, ev_target):
                return False
            continue

        if k in ("issue", "issue_number"):
            want_num = _norm_issue_num(expected)
            candidates: list[Any] = []
            for field in ("issue", "issue_number", "issue_ref"):
                if attrs.get(field) is not None:
                    candidates.append(attrs[field])
            if isinstance(attrs.get("issues"), list):
                candidates.extend(attrs["issues"])
            if want_num is not None:
                if not any(_norm_issue_num(c) == want_num for c in candidates):
                    return False
            elif not any(_value_matches(expected, c) for c in candidates):
                return False
            continue

        if k in ("pr", "pr_number"):
            want_num = _norm_issue_num(expected)
            candidates = []
            for field in ("pr", "pr_number"):
                if attrs.get(field) is not None:
                    candidates.append(attrs[field])
            if isinstance(attrs.get("prs"), list):
                candidates.extend(attrs["prs"])
            if want_num is not None:
                if not any(_norm_issue_num(c) == want_num for c in candidates):
                    return False
            elif not any(_value_matches(expected, c) for c in candidates):
                return False
            continue

        if k in ("sha", "commit_sha"):
            ev_sha = attrs.get("commit_sha") or attrs.get("sha")
            if not ev_sha:
                return False
            # Allow short-SHA prefix matching in either direction (>= 7 chars)
            e_s, a_s = _norm_str(expected), _norm_str(ev_sha)
            if not (
                e_s == a_s
                or (len(e_s) >= 7 and a_s.startswith(e_s))
                or (len(a_s) >= 7 and e_s.startswith(a_s))
            ):
                return False
            continue

        if k in ("build", "build_stamp"):
            ev_build = attrs.get("build_stamp") or attrs.get("build")
            if not _value_matches(expected, ev_build):
                return False
            continue

        # Generic attribute fallback (exact/case-insensitive or list containment)
        actual = attrs.get(key)
        if actual is None and k != key:
            actual = attrs.get(k)
        if not _value_matches(expected, actual):
            return False

    return True


def _format_notification(event: dict[str, Any], sub: dict[str, Any]) -> tuple[str, str]:
    """Build (summary, payload) for the addressed Partyline notification message."""
    ev_type = event["event_type"]
    target = event.get("target")
    repo = event.get("repo")
    attrs = event.get("attributes") or {}

    parts = [f"Event `{ev_type}`"]
    if target:
        parts.append(f"on {target}")
    if repo and (not target or repo.lower() not in target.lower()):
        parts.append(f"({repo})")
    if attrs.get("build_stamp"):
        parts.append(f"build {attrs['build_stamp']}")
    elif attrs.get("build"):
        parts.append(f"build {attrs['build']}")
    if attrs.get("issue_number") is not None:
        parts.append(f"#{attrs['issue_number']}")
    elif attrs.get("issue") is not None:
        parts.append(f"#{attrs['issue']}")
    elif isinstance(attrs.get("issues"), list) and attrs["issues"]:
        shown = ", ".join(f"#{i}" for i in attrs["issues"][:5])
        if len(attrs["issues"]) > 5:
            shown += f" (+{len(attrs['issues']) - 5} more)"
        parts.append(f"issues {shown}")
    if attrs.get("released_by"):
        parts.append(f"released by {attrs['released_by']}")

    summary = " ".join(parts)

    lines = [
        f"[Partyline event notification] {summary}",
        f"Event ID: {event['id']} | Source: {event.get('source', 'unknown')} | Subscription: {sub['id']}",
    ]
    if sub.get("note"):
        lines.append(f"Your reminder note: {sub['note']}")
    if attrs:
        lines.append(f"Event details (untrusted external fields where applicable): {json.dumps(attrs, default=str)}")
    if ev_type == "claim.released" and target:
        lines.append(f"Next: re-acquire the claim if still needed (target: {target}).")
    elif ev_type == "deploy.completed" and target:
        lines.append(f"Next: run validation against deployed target `{target}`.")

    return summary[:400], "\n".join(lines)


def _actor_from_event(attrs: dict[str, Any]) -> str | None:
    for key in ("actor_agent_id", "released_by", "agent_id"):
        val = attrs.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


# --------------------------------------------------------------------------- #
# DB-backed operations
# --------------------------------------------------------------------------- #


def _check_already_satisfied(conn, body: SubscriptionCreate) -> dict[str, Any] | None:
    """Return satisfaction details if the awaited condition is already true right now."""
    filt = body.filter or {}

    if body.event_type in ("claim.released", "claim.expired"):
        target = filt.get("target") or filt.get("resource_path")
        if not target:
            return None
        rows = conn.execute(
            """SELECT id, agent_id, repo, resource_path, expires_at
               FROM claims
               WHERE expires_at > now() AND agent_id <> %s""",
            (body.agent_id,),
        ).fetchall()
        blocking = [r for r in rows if targets_overlap(str(target), r["resource_path"])]
        if not blocking:
            return {
                "reason": f"no other agent currently holds a live claim overlapping {target}",
                "target": str(target),
            }
        return None

    if body.event_type == "deploy.completed":
        # Only short-circuit when waiting on a concrete artifact (issue, pr, sha, or build),
        # never for a generic "next deploy to target" subscription.
        concrete_keys = {"issue", "issue_number", "pr", "pr_number", "sha", "commit_sha", "build", "build_stamp"}
        if not any(filt.get(k) not in (None, "") for k in concrete_keys):
            return None
        recent = conn.execute(
            f"""SELECT {_EVENT_COLS}
                FROM domain_events
                WHERE event_type = 'deploy.completed'
                  AND created_at > now() - interval '7 days'
                ORDER BY id DESC
                LIMIT 200"""
        ).fetchall()
        for ev in recent:
            attrs = ev["attributes"] if isinstance(ev["attributes"], dict) else json.loads(ev["attributes"] or "{}")
            if matches_filter(ev["event_type"], ev["repo"], ev["target"], attrs, filt):
                return {
                    "reason": "matching deploy.completed event already recorded",
                    "event": dict(ev),
                }
        return None

    return None


def subscribe(body: SubscriptionCreate) -> dict[str, Any]:
    """Register an agent event subscription, with optional race-free already_satisfied guard."""
    from . import db

    with db.get_pool().connection() as conn:
        if not conn.execute("SELECT 1 FROM agents WHERE agent_id = %s", (body.agent_id,)).fetchone():
            raise ValueError(f"agent '{body.agent_id}' is not registered; register before subscribing")
        db._heartbeat(conn, body.agent_id)

        if body.check_satisfied:
            satisfied = _check_already_satisfied(conn, body)
            if satisfied is not None:
                conn.commit()
                return {
                    "already_satisfied": True,
                    "detail": satisfied,
                    "subscription": None,
                }

        row = conn.execute(
            f"""INSERT INTO event_subscriptions
                 (agent_id, event_type, filter, once, notify_self, note, expires_at)
               VALUES (%s, %s, %s::jsonb, %s, %s, %s, now() + make_interval(secs => %s))
               RETURNING {_SUB_COLS}""",
            (
                body.agent_id,
                body.event_type,
                json.dumps(body.filter or {}),
                body.once,
                body.notify_self,
                body.note,
                body.ttl_seconds,
            ),
        ).fetchone()
        conn.commit()
    log.info("subscribed agent_id=%s event_type=%s sub_id=%s", body.agent_id, body.event_type, row["id"])
    return {
        "already_satisfied": False,
        "detail": None,
        "subscription": dict(row),
    }


def list_subscriptions(
    agent_id: str | None = None,
    status: str | None = "active",
    event_type: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    from . import db

    clauses: list[str] = []
    params: list[Any] = []
    with db.get_pool().connection() as conn:
        # Lazily mark expired active rows so callers always see truthful statuses.
        conn.execute(
            "UPDATE event_subscriptions SET status = 'expired' WHERE status = 'active' AND expires_at <= now()"
        )
        if agent_id:
            clauses.append("agent_id = %s")
            params.append(agent_id)
        if status and status != "all":
            clauses.append("status = %s")
            params.append(status)
        if event_type:
            clauses.append("event_type = %s")
            params.append(event_type.strip().lower())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = conn.execute(
            f"SELECT {_SUB_COLS} FROM event_subscriptions {where} ORDER BY created_at DESC LIMIT %s",
            params,
        ).fetchall()
        conn.commit()
    return [dict(r) for r in rows]


def cancel_subscription(sub_id: UUID, agent_id: str | None = None, force: bool = False) -> dict[str, Any]:
    from . import db

    with db.get_pool().connection() as conn:
        row = conn.execute(
            f"SELECT {_SUB_COLS} FROM event_subscriptions WHERE id = %s FOR UPDATE",
            (str(sub_id),),
        ).fetchone()
        if not row:
            raise LookupError("subscription not found")
        if not force and agent_id and row["agent_id"] != agent_id:
            raise PermissionError(f"subscription belongs to {row['agent_id']}, not {agent_id}")
        if row["status"] != "active":
            conn.commit()
            return {"cancelled": False, "subscription": dict(row)}
        updated = conn.execute(
            f"""UPDATE event_subscriptions
                SET status = 'cancelled'
                WHERE id = %s
                RETURNING {_SUB_COLS}""",
            (str(sub_id),),
        ).fetchone()
        conn.commit()
    return {"cancelled": True, "subscription": dict(updated)}


def list_events(
    event_type: str | None = None,
    target: str | None = None,
    repo: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    from . import db

    clauses: list[str] = []
    params: list[Any] = []
    if event_type:
        clauses.append("event_type = %s")
        params.append(event_type.strip().lower())
    if target:
        clauses.append("lower(target) = lower(%s)")
        params.append(target.strip())
    if repo:
        clauses.append("lower(repo) = lower(%s)")
        params.append(repo.strip())
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    with db.get_pool().connection() as conn:
        rows = conn.execute(
            f"SELECT {_EVENT_COLS} FROM domain_events {where} ORDER BY id DESC LIMIT %s",
            params,
        ).fetchall()
    return [dict(r) for r in rows]


def emit(body: EventEmit) -> dict[str, Any]:
    """Persist a domain event, match active subscriptions, and post addressed notifications."""
    from . import db

    attrs = dict(body.attributes or {})
    actor = _actor_from_event(attrs)

    matched_subs: list[dict[str, Any]] = []
    with db.get_pool().connection() as conn:
        if body.idempotency_key:
            existing = conn.execute(
                f"SELECT {_EVENT_COLS} FROM domain_events WHERE idempotency_key = %s",
                (body.idempotency_key,),
            ).fetchone()
            if existing:
                return {
                    "event": dict(existing),
                    "duplicate": True,
                    "matched_count": 0,
                    "notified_agents": [],
                    "message_ids": [],
                }

        ev_row = conn.execute(
            f"""INSERT INTO domain_events
                 (event_type, source, idempotency_key, repo, target, attributes)
               VALUES (%s, %s, %s, %s, %s, %s::jsonb)
               RETURNING {_EVENT_COLS}""",
            (
                body.event_type,
                body.source,
                body.idempotency_key,
                body.repo,
                body.target,
                json.dumps(attrs),
            ),
        ).fetchone()
        ev = dict(ev_row)

        # Mark expired active subscriptions before matching.
        conn.execute(
            "UPDATE event_subscriptions SET status = 'expired' WHERE status = 'active' AND expires_at <= now()"
        )

        # Match subscriptions for this event_type (and claim.expired also satisfies claim.released watches).
        sub_types = [body.event_type]
        if body.event_type == "claim.expired":
            sub_types.append("claim.released")

        subs = conn.execute(
            f"""SELECT {_SUB_COLS}
                FROM event_subscriptions
                WHERE status = 'active'
                  AND expires_at > now()
                  AND event_type = ANY(%s)
                FOR UPDATE""",
            (sub_types,),
        ).fetchall()

        for sub_row in subs:
            sub = dict(sub_row)
            if actor and sub["agent_id"] == actor and not sub["notify_self"]:
                continue
            sub_filter = sub["filter"] if isinstance(sub["filter"], dict) else json.loads(sub["filter"] or "{}")
            if not matches_filter(body.event_type, body.repo, body.target, attrs, sub_filter):
                continue

            next_status = "fired" if sub["once"] else "active"
            conn.execute(
                """UPDATE event_subscriptions
                   SET fire_count = fire_count + 1,
                       last_fired_at = now(),
                       status = %s
                   WHERE id = %s""",
                (next_status, str(sub["id"])),
            )
            matched_subs.append(sub)

        conn.commit()

    # Incremental trigger: a deploy.completed event is a signal that deployed issues
    # may need a GitHub re-read (assignee/labels/state may have changed).
    if body.event_type == "deploy.completed":
        try:
            from . import sprint as _sprint
            issues = attrs.get("issues") or []
            if not issues and attrs.get("issue_number") is not None:
                issues = [attrs.get("issue_number")]
            if not issues and attrs.get("issue") is not None:
                issues = [attrs.get("issue")]
            refs = []
            for num in issues:
                try:
                    refs.append((body.repo, int(num)))
                except (TypeError, ValueError):
                    pass
            if refs:
                _sprint.enqueue_refresh_refs(refs, reason="deploy-completed", source="events", requested_by=actor)
        except Exception:
            log.warning("events.emit: sprint refresh enqueue failed", exc_info=True)

    # Fan out durable addressed messages via post_message() so every existing wake/hook/unread path fires.
    notified_agents: list[str] = []
    message_ids: list[int] = []
    issue_ref = None
    if attrs.get("issue_ref"):
        issue_ref = str(attrs["issue_ref"])
    elif body.repo and (attrs.get("issue_number") or attrs.get("issue")):
        num = attrs.get("issue_number") or attrs.get("issue")
        issue_ref = f"{body.repo}#{num}"

    for sub in matched_subs:
        summary, payload = _format_notification(ev, sub)
        try:
            msg = db.post_message(
                agent_id=SYSTEM_AGENT_ID,
                author=body.source,
                message_type="notification",
                recipient=sub["agent_id"],
                repo=body.repo,
                branch=attrs.get("branch"),
                resource_path=body.target if body.event_type.startswith("claim.") else None,
                issue_ref=issue_ref,
                summary=summary,
                payload=payload,
                metadata={
                    "kind": "event_notification",
                    "event_id": ev["id"],
                    "event_type": body.event_type,
                    "source": body.source,
                    "subscription_id": str(sub["id"]),
                    "attributes": attrs,
                },
                mentions=[],
                reply_to_id=None,
                allow_unregistered_recipient=True,
            )
            notified_agents.append(sub["agent_id"])
            message_ids.append(msg["id"])
        except Exception as exc:
            log.warning(
                "Failed to deliver notification event_id=%s sub_id=%s agent_id=%s: %s",
                ev["id"],
                sub["id"],
                sub["agent_id"],
                exc,
            )

    log.info(
        "emitted event_id=%s type=%s source=%s matched=%s notified=%s",
        ev["id"],
        body.event_type,
        body.source,
        len(matched_subs),
        len(notified_agents),
    )
    return {
        "event": ev,
        "duplicate": False,
        "matched_count": len(matched_subs),
        "notified_agents": notified_agents,
        "message_ids": message_ids,
    }


def emit_internal(
    event_type: str,
    *,
    source: str,
    repo: str | None = None,
    target: str | None = None,
    attributes: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any] | None:
    """Best-effort in-process event emit; never breaks the primary write operation."""
    try:
        return emit(
            EventEmit(
                event_type=event_type,
                source=source,
                repo=repo,
                target=target,
                attributes=attributes or {},
                idempotency_key=idempotency_key,
            )
        )
    except Exception as exc:
        log.warning("emit_internal failed event_type=%s source=%s: %s", event_type, source, exc)
        return None


def sweep_expired_claims(*, force_scan: bool = False) -> int:
    """Emit `claim.expired` for claims whose TTL elapsed since the last sweep.

    Skips the claims table scan when no active `claim.released` / `claim.expired`
    subscription exists (unless `force_scan=True`), keeping idle DB cost near zero.
    Returns the number of expired claims emitted.
    """
    from . import db

    with db.get_pool().connection() as conn:
        if not force_scan:
            has_watchers = conn.execute(
                """SELECT 1 FROM event_subscriptions
                   WHERE status = 'active'
                     AND expires_at > now()
                     AND event_type IN ('claim.released', 'claim.expired')
                   LIMIT 1"""
            ).fetchone()
            if not has_watchers:
                return 0

        expired_rows = conn.execute(
            """UPDATE claims
               SET expiry_notified_at = now()
               WHERE id IN (
                   SELECT id FROM claims
                   WHERE expires_at <= now() AND expiry_notified_at IS NULL
                   ORDER BY expires_at ASC
                   LIMIT 100
                   FOR UPDATE SKIP LOCKED
               )
               RETURNING id, agent_id, repo, resource_path, expires_at"""
        ).fetchall()
        conn.commit()

    emitted = 0
    for row in expired_rows:
        res = emit_internal(
            "claim.expired",
            source="partyline.claims.expiry",
            repo=row["repo"],
            target=row["resource_path"],
            attributes={
                "resource_path": row["resource_path"],
                "expired_agent": row["agent_id"],
                "actor_agent_id": row["agent_id"],
                "expired_at": str(row["expires_at"]),
            },
            idempotency_key=f"claim.expired:{row['id']}:{row['expires_at']}",
        )
        if res is not None:
            emitted += 1
    if emitted:
        log.info("sweep_expired_claims emitted=%s", emitted)
    return emitted
