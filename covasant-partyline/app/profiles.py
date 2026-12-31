"""Personal settings and private contact details (#144).

Stores a person's (or seat's) dashboard theme (`light`, `dark`, `system`) and optional contact
details (`email`, `teams`, `mobile`, `timezone`, `quiet_hours_start`, `quiet_hours_end`,
`preferred_channel`). Sending alerts is #145.

Privacy rules:
- Contact details are visible only to that person and to admins.
- They are never returned by agent lists, messages, logs, or MCP calls for other seats.
- Reading, changing, or deleting a profile requires that seat itself (with its proof when it
  holds a role) or an admin with proof.
"""
from __future__ import annotations

import re
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator

from . import deciders, people

Theme = Literal["light", "dark", "system"]
Channel = Literal["dashboard", "email", "teams", "mobile"]

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_MOBILE_RE = re.compile(r"^\+?[0-9][0-9 \-().]{6,22}[0-9]$")
_HHMM_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class ProfileUpdate(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    theme: Theme | None = None
    email: str | None = Field(None, max_length=254)
    teams: str | None = Field(None, max_length=254)
    mobile: str | None = Field(None, max_length=40)
    timezone: str | None = Field(None, max_length=100)
    quiet_hours_start: str | None = None
    quiet_hours_end: str | None = None
    preferred_channel: Channel | None = None

    @field_validator("agent_id")
    @classmethod
    def _strip_agent(cls, v: str) -> str:
        return v.strip()

    @field_validator("email")
    @classmethod
    def _check_email(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if not _EMAIL_RE.match(v):
            raise ValueError(f"invalid email address: {v!r}")
        return v.lower()

    @field_validator("mobile")
    @classmethod
    def _check_mobile(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if not _MOBILE_RE.match(v):
            raise ValueError(f"invalid mobile number: {v!r}")
        return v

    @field_validator("teams")
    @classmethod
    def _check_teams(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, KeyError):
            raise ValueError(f"unknown timezone: {v!r}")
        return v

    @field_validator("quiet_hours_start", "quiet_hours_end")
    @classmethod
    def _check_hhmm(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if not _HHMM_RE.match(v):
            raise ValueError(f"time must be HH:MM (24-hour): {v!r}")
        return v


def _authorize(conn, target: str, caller: str, proof: str | None) -> tuple[str, str]:
    target_id = people.person_of(conn, people.as_registered(conn, target.strip()))
    caller_id = people.person_of(conn, caller.strip())
    is_admin = caller_id in deciders.admins(conn)
    if is_admin and caller_id != target_id:
        deciders.check_key(conn, caller_id, proof)
        return target_id, caller_id
    if caller_id != target_id:
        raise PermissionError(f"{caller_id} may not access the profile of {target_id}")
    if target_id in deciders.holders(conn):
        deciders.check_key(conn, target_id, proof)
    return target_id, caller_id


def _default(agent_id: str) -> dict:
    return {
        "agent_id": agent_id,
        "theme": "system",
        "email": None,
        "teams": None,
        "mobile": None,
        "timezone": None,
        "quiet_hours_start": None,
        "quiet_hours_end": None,
        "preferred_channel": None,
        "updated_at": None,
    }


def get_profile(target: str, caller: str, proof: str | None = None) -> dict:
    from . import db

    with db.get_pool().connection() as conn:
        target_id, _ = _authorize(conn, target, caller, proof)
        row = conn.execute(
            """SELECT agent_id, theme, email, teams, mobile, timezone,
                      quiet_hours_start, quiet_hours_end, preferred_channel, updated_at
                 FROM user_profiles WHERE agent_id = %s""",
            (target_id,),
        ).fetchone()
    return row or _default(target_id)


def update_profile(target: str, body: ProfileUpdate, proof: str | None = None) -> dict:
    from . import db

    with db.get_pool().connection() as conn:
        target_id, _ = _authorize(conn, target, body.agent_id, proof)
        if not conn.execute("SELECT 1 FROM agents WHERE agent_id = %s", (target_id,)).fetchone():
            raise LookupError(f"no agent has registered as {target_id}")
        cur = conn.execute(
            """SELECT theme, email, teams, mobile, timezone,
                      quiet_hours_start, quiet_hours_end, preferred_channel
                 FROM user_profiles WHERE agent_id = %s""",
            (target_id,),
        ).fetchone() or {}
        fields = body.model_fields_set - {"agent_id"}
        vals = {
            "theme": body.theme if "theme" in fields and body.theme is not None else cur.get("theme", "system"),
            "email": body.email if "email" in fields else cur.get("email"),
            "teams": body.teams if "teams" in fields else cur.get("teams"),
            "mobile": body.mobile if "mobile" in fields else cur.get("mobile"),
            "timezone": body.timezone if "timezone" in fields else cur.get("timezone"),
            "quiet_hours_start": body.quiet_hours_start if "quiet_hours_start" in fields else cur.get("quiet_hours_start"),
            "quiet_hours_end": body.quiet_hours_end if "quiet_hours_end" in fields else cur.get("quiet_hours_end"),
            "preferred_channel": body.preferred_channel if "preferred_channel" in fields else cur.get("preferred_channel"),
        }
        row = conn.execute(
            """INSERT INTO user_profiles
                   (agent_id, theme, email, teams, mobile, timezone,
                    quiet_hours_start, quiet_hours_end, preferred_channel, updated_at)
               VALUES (%(agent_id)s, %(theme)s, %(email)s, %(teams)s, %(mobile)s, %(timezone)s,
                       %(quiet_hours_start)s, %(quiet_hours_end)s, %(preferred_channel)s, now())
               ON CONFLICT (agent_id) DO UPDATE SET
                   theme = EXCLUDED.theme,
                   email = EXCLUDED.email,
                   teams = EXCLUDED.teams,
                   mobile = EXCLUDED.mobile,
                   timezone = EXCLUDED.timezone,
                   quiet_hours_start = EXCLUDED.quiet_hours_start,
                   quiet_hours_end = EXCLUDED.quiet_hours_end,
                   preferred_channel = EXCLUDED.preferred_channel,
                   updated_at = now()
               RETURNING agent_id, theme, email, teams, mobile, timezone,
                         quiet_hours_start, quiet_hours_end, preferred_channel, updated_at""",
            {"agent_id": target_id, **vals},
        ).fetchone()
        conn.commit()
    return row


def delete_profile(target: str, caller: str, proof: str | None = None) -> dict:
    from . import db

    with db.get_pool().connection() as conn:
        target_id, _ = _authorize(conn, target, caller, proof)
        deleted = conn.execute("DELETE FROM user_profiles WHERE agent_id = %s", (target_id,)).rowcount > 0
        conn.commit()
    return {"agent_id": target_id, "deleted": deleted}
