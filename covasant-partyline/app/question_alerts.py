"""External Teams webhook alerts for questions waiting on decision makers (#145).

- Posts a clean Teams-compatible JSON payload with question, recommendation, and dashboard link.
- Respects per-person alert rules (`scope`: `decisions` | `all`, `enabled`, `delay_seconds`,
  `reminder_seconds`, optional `webhook_url` override falling back to `PARTYLINE_TEAMS_WEBHOOK_URL`).
- Respects the person's quiet hours from `user_profiles` (#144).
- Answering or withdrawing a question cancels any pending alerts.
- A failing webhook NEVER blocks or slows asking; failures are recorded in `alert_deliveries`
  and exposed to admins via `GET /api/alerts/failures`.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator

from . import deciders, people

log = logging.getLogger("partyline.alerts")

Scope = Literal["decisions", "all"]


class AlertRuleUpdate(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    enabled: bool = True
    scope: Scope = "decisions"
    delay_seconds: int = Field(0, ge=0, le=86400)
    reminder_seconds: int | None = Field(None, ge=60, le=604800)
    webhook_url: str | None = Field(None, max_length=1000)

    @field_validator("agent_id")
    @classmethod
    def _strip_agent(cls, v: str) -> str:
        return v.strip()

    @field_validator("webhook_url")
    @classmethod
    def _check_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if not v.startswith(("https://", "http://")):
            raise ValueError("webhook_url must start with https:// or http://")
        return v


class TestAlertRequest(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    seat: str | None = Field(None, max_length=200)
    webhook_url: str | None = Field(None, max_length=1000)

    @field_validator("agent_id")
    @classmethod
    def _strip_agent(cls, v: str) -> str:
        return v.strip()


def _authorize(conn, target: str, caller: str, proof: str | None) -> str:
    target_id = people.person_of(conn, people.as_registered(conn, target.strip()))
    caller_id = people.person_of(conn, caller.strip())
    if caller_id in deciders.admins(conn) and caller_id != target_id:
        deciders.check_key(conn, caller_id, proof)
        return target_id
    if caller_id != target_id:
        raise PermissionError(f"{caller_id} may not access alert rules for {target_id}")
    if target_id in deciders.holders(conn):
        deciders.check_key(conn, target_id, proof)
    return target_id


def _default_rule(agent_id: str) -> dict:
    return {
        "agent_id": agent_id,
        "enabled": True,
        "scope": "decisions",
        "delay_seconds": 0,
        "reminder_seconds": None,
        "webhook_url": None,
        "updated_at": None,
    }


def get_rule(target: str, caller: str, proof: str | None = None) -> dict:
    from . import db

    with db.get_pool().connection() as conn:
        target_id = _authorize(conn, target, caller, proof)
        row = conn.execute(
            """SELECT agent_id, enabled, scope, delay_seconds, reminder_seconds, webhook_url, updated_at
                 FROM alert_rules WHERE agent_id = %s""",
            (target_id,),
        ).fetchone()
    return row or _default_rule(target_id)


def update_rule(target: str, body: AlertRuleUpdate, proof: str | None = None) -> dict:
    from . import db

    with db.get_pool().connection() as conn:
        target_id = _authorize(conn, target, body.agent_id, proof)
        row = conn.execute(
            """INSERT INTO alert_rules (agent_id, enabled, scope, delay_seconds, reminder_seconds, webhook_url, updated_at)
               VALUES (%s, %s, %s, %s, %s, %s, now())
               ON CONFLICT (agent_id) DO UPDATE SET
                   enabled = EXCLUDED.enabled,
                   scope = EXCLUDED.scope,
                   delay_seconds = EXCLUDED.delay_seconds,
                   reminder_seconds = EXCLUDED.reminder_seconds,
                   webhook_url = EXCLUDED.webhook_url,
                   updated_at = now()
               RETURNING agent_id, enabled, scope, delay_seconds, reminder_seconds, webhook_url, updated_at""",
            (target_id, body.enabled, body.scope, body.delay_seconds, body.reminder_seconds, body.webhook_url),
        ).fetchone()
        conn.commit()
    return row


def in_quiet_hours(profile: dict | None, now: datetime | None = None) -> bool:
    """Return True if `now` falls within the person's configured quiet hours."""
    if not profile:
        return False
    start, end = profile.get("quiet_hours_start"), profile.get("quiet_hours_end")
    if not start or not end:
        return False
    now = now or datetime.now(timezone.utc)
    try:
        tz = ZoneInfo(profile["timezone"]) if profile.get("timezone") else timezone.utc
    except Exception:
        tz = timezone.utc
    local = now.astimezone(tz)
    cur = local.hour * 60 + local.minute
    sh, sm = (int(x) for x in start.split(":"))
    eh, em = (int(x) for x in end.split(":"))
    s_min, e_min = sh * 60 + sm, eh * 60 + em
    if s_min <= e_min:
        return s_min <= cur < e_min
    return cur >= s_min or cur < e_min


def build_teams_payload(questions: list[dict], base_url: str = "") -> dict:
    """Build a Teams webhook payload (MessageCard) combining 1 or more questions."""
    base = (base_url or os.getenv("PARTYLINE_PUBLIC_URL") or "").rstrip("/")
    if len(questions) == 1:
        q = questions[0]
        title = f"Partyline decision needed: #{q['id']}" if q.get("needs_decision") else f"Partyline question: #{q['id']}"
        link = f"{base}/?tab=questions&q={q['id']}" if base else f"?tab=questions&q={q['id']}"
        rec = q.get("recommendation") or "none"
        return {
            "@type": "MessageCard",
            "@context": "http://schema.org/extensions",
            "summary": title,
            "title": title,
            "text": f"{q.get('question', '')}\n\n**Recommended:** {rec}",
            "potentialAction": [
                {"@type": "OpenUri", "name": "Open in Partyline", "targets": [{"os": "default", "uri": link}]}
            ],
        }
    lines = [f"- **#{q['id']}**: {q.get('question', '')} *(rec: {q.get('recommendation') or 'none'})*" for q in questions]
    link = f"{base}/?tab=questions" if base else "?tab=questions"
    return {
        "@type": "MessageCard",
        "@context": "http://schema.org/extensions",
        "summary": f"{len(questions)} Partyline questions waiting",
        "title": f"{len(questions)} Partyline questions waiting",
        "text": "\n".join(lines),
        "potentialAction": [
            {"@type": "OpenUri", "name": "Open Questions", "targets": [{"os": "default", "uri": link}]}
        ],
    }


def _post_webhook(url: str, payload: dict, timeout: float = 5.0) -> tuple[bool, str | None]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if 200 <= resp.status < 300:
                return True, None
            return False, f"HTTP {resp.status}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def cancel_for_question(conn, question_id: int) -> int:
    """Cancel any pending alerts for a question that was answered or withdrawn."""
    return conn.execute(
        "UPDATE alert_deliveries SET state = 'cancelled' WHERE question_id = %s AND state = 'pending'",
        (question_id,),
    ).rowcount


def _default_webhook() -> str | None:
    return (os.getenv("PARTYLINE_TEAMS_WEBHOOK_URL") or "").strip() or None


def dispatch_for_question(question: dict, base_url: str = "", now: datetime | None = None) -> list[dict]:
    """Send (or record suppressed/failed) Teams alerts for a newly asked question.

    Never raises: a failing channel must never block or fail asking a question.
    """
    from . import db

    deliveries: list[dict] = []
    try:
        with db.get_pool().connection() as conn:
            asker = question.get("asker")
            if question.get("needs_decision"):
                candidates = [m for m in deciders.names(conn) if m != asker]
            else:
                explicit = [x for x in [question.get("waiting_on"), *(question.get("mentions") or [])] if x and x != asker]
                candidates = list(dict.fromkeys(explicit))
            if not candidates:
                return []

            rules = {
                r["agent_id"]: r
                for r in conn.execute("SELECT * FROM alert_rules WHERE agent_id = ANY(%s)", (candidates,)).fetchall()
            }
            profs = {
                r["agent_id"]: r
                for r in conn.execute("SELECT * FROM user_profiles WHERE agent_id = ANY(%s)", (candidates,)).fetchall()
            }
            default_hook = _default_webhook()
            payload = build_teams_payload([question], base_url)

            for recipient in candidates:
                rule = rules.get(recipient) or _default_rule(recipient)
                if not rule["enabled"]:
                    continue
                if not question.get("needs_decision") and rule["scope"] != "all":
                    continue
                # Suppress duplicate alert for the same (question, recipient)
                exists = conn.execute(
                    "SELECT 1 FROM alert_deliveries WHERE question_id = %s AND recipient = %s AND state IN ('pending', 'sent')",
                    (question["id"], recipient),
                ).fetchone()
                if exists:
                    continue
                if in_quiet_hours(profs.get(recipient), now):
                    row = conn.execute(
                        """INSERT INTO alert_deliveries (question_id, recipient, channel, state, error, payload)
                           VALUES (%s, %s, 'teams', 'suppressed', 'quiet hours', %s::jsonb) RETURNING *""",
                        (question["id"], recipient, json.dumps(payload)),
                    ).fetchone()
                    deliveries.append(row)
                    continue
                hook = rule.get("webhook_url") or default_hook
                if not hook:
                    continue
                ok, err = _post_webhook(hook, payload)
                row = conn.execute(
                    """INSERT INTO alert_deliveries (question_id, recipient, channel, state, error, payload, sent_at)
                       VALUES (%s, %s, 'teams', %s, %s, %s::jsonb, CASE WHEN %s THEN now() ELSE NULL END)
                       RETURNING *""",
                    (question["id"], recipient, "sent" if ok else "failed", err, json.dumps(payload), ok),
                ).fetchone()
                deliveries.append(row)
            conn.commit()
    except Exception:
        log.warning("alert dispatch failed for question %s", question.get("id"), exc_info=True)
    return deliveries


def send_test_alert(body: TestAlertRequest, proof: str | None = None, base_url: str = "") -> dict:
    from . import db

    with db.get_pool().connection() as conn:
        target = _authorize(conn, body.seat or body.agent_id, body.agent_id, proof)
        rule = conn.execute("SELECT webhook_url FROM alert_rules WHERE agent_id = %s", (target,)).fetchone()
        hook = body.webhook_url or (rule and rule["webhook_url"]) or _default_webhook()
        if not hook:
            raise ValueError("no Teams webhook URL configured (set webhook_url on your rule or PARTYLINE_TEAMS_WEBHOOK_URL)")
        payload = build_teams_payload(
            [{"id": 0, "question": f"Test alert for {target}", "recommendation": "Ignore — this is a test", "needs_decision": True}],
            base_url,
        )
        ok, err = _post_webhook(hook, payload)
        row = conn.execute(
            """INSERT INTO alert_deliveries (question_id, recipient, channel, state, error, payload, sent_at)
               VALUES (NULL, %s, 'teams', %s, %s, %s::jsonb, CASE WHEN %s THEN now() ELSE NULL END)
               RETURNING *""",
            (target, "sent" if ok else "failed", err, json.dumps(payload), ok),
        ).fetchone()
        conn.commit()
    return row


def list_failures(limit: int = 50) -> list[dict]:
    from . import db

    with db.get_pool().connection() as conn:
        return conn.execute(
            "SELECT * FROM alert_deliveries WHERE state = 'failed' ORDER BY id DESC LIMIT %s",
            (limit,),
        ).fetchall()
