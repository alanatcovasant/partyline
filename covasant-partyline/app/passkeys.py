"""Passkeys (#142): a person confirms with fingerprint, face or PIN instead of pasting a decision key.

The sign-in email says whose login is used; agents that share the login carry it too. A passkey needs a gesture on
the person's own device, so it shows the person is there. One confirmation gives that browser a session, which is
accepted wherever the seat's decision key is (`deciders.check_key`) and ends after SESSION_HOURS.

The FIRST passkey of a decision maker needs only the sign-in; every later one needs a session or the key. Asking
for the key the first time would protect nothing: whoever misuses the login can already grant the role. Standard
WebAuthn, so it works on any host, but a passkey belongs to one web address (`site`).
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
from urllib.parse import urlsplit

import webauthn
from webauthn.helpers import bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor, ResidentKeyRequirement, UserVerificationRequirement,
)

from . import people
from .config import strong_databricks_runtime

SESSION_PREFIX = "plses_"
SESSION_HOURS = 8
CHALLENGE_MINUTES = 5


def site(host: str | None, env=os.environ) -> tuple[str, str]:
    """(domain, origin) passkeys are bound to. Configured, never taken from the request, except on this machine."""
    url = (env.get("PARTYLINE_PUBLIC_URL") or "").strip()
    if not url and strong_databricks_runtime(env):
        url = (env.get("DATABRICKS_APP_URL") or "").strip() or f"https://{host}"  # its proxy routes by this host
    if not url and urlsplit(f"//{host or ''}").hostname in ("localhost", "127.0.0.1"):
        url = f"http://localhost:{urlsplit(f'//{host}').port or 80}"
    if not url:
        raise ValueError("passkeys need PARTYLINE_PUBLIC_URL, the address people open in their browser")
    parts = urlsplit(url if "://" in url else f"https://{url}")
    return parts.hostname, f"{parts.scheme}://{parts.netloc}"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def session_ok(conn, person: str, token: str) -> bool:
    return conn.execute("SELECT 1 FROM person_sessions WHERE token_hash = %s AND person = %s AND expires_at > now()",
                        (_hash(token), person)).fetchone() is not None


def drop(conn, person: str, passkeys: bool = False) -> int:
    """End a person's sessions and, for a lost or unknown device, forget their passkeys as well."""
    conn.execute("DELETE FROM person_sessions WHERE person = %s", (person,))
    return conn.execute("DELETE FROM passkeys WHERE person = %s", (person,)).rowcount if passkeys else 0


def listed(conn, person: str) -> list[dict]:
    return conn.execute("SELECT credential_id AS id, label, created_at, last_used_at FROM passkeys "
                        "WHERE person = %s ORDER BY created_at", (person,)).fetchall()


def _decider(conn, person: str | None) -> str:
    from . import deciders

    if not person:
        raise PermissionError("this request has no verified sign-in, so there is no person to confirm")
    if person not in deciders.names(conn):
        raise PermissionError(f"{person} is not a decision maker, so there is nothing to confirm")
    return person


def start(person: str | None, host: str | None, add: bool = False, proof: str | None = None) -> dict:
    """What the browser needs to ask for a gesture: `login` when the person has a passkey, else `register`."""
    from . import db, deciders

    domain, _ = site(host)
    with db.get_pool().connection() as conn:
        person = _decider(conn, person)
        known = [PublicKeyCredentialDescriptor(id=webauthn.base64url_to_bytes(k["id"])) for k in listed(conn, person)]
        if add and known:
            deciders.check_key(conn, person, proof)
        kind = "register" if add or not known else "login"
        if kind == "register":
            options = webauthn.generate_registration_options(
                rp_id=domain, rp_name="Partyline", user_name=person, user_id=hashlib.sha256(person.encode()).digest(),
                exclude_credentials=known, authenticator_selection=AuthenticatorSelectionCriteria(
                    resident_key=ResidentKeyRequirement.PREFERRED,
                    user_verification=UserVerificationRequirement.REQUIRED))
        else:
            options = webauthn.generate_authentication_options(
                rp_id=domain, allow_credentials=known, user_verification=UserVerificationRequirement.REQUIRED)
        conn.execute("DELETE FROM passkey_challenges WHERE expires_at < now()")
        conn.execute("""INSERT INTO passkey_challenges (challenge, person, kind, added_with_proof, expires_at)
                        VALUES (%s, %s, %s, %s, now() + make_interval(mins => %s))""",
                     (bytes_to_base64url(options.challenge), person, kind, bool(add and known), CHALLENGE_MINUTES))
        conn.commit()
    return {"kind": kind, "options": json.loads(webauthn.options_to_json(options))}


def _challenge_of(credential: dict) -> str:
    try:
        data = json.loads(webauthn.base64url_to_bytes(credential["response"]["clientDataJSON"]))
        return str(data["challenge"])
    except Exception:  # anything a caller can put there; all of it means the same
        raise ValueError("that is not a passkey response")


def finish(person: str | None, host: str | None, credential: dict, label: str | None = None) -> dict:
    """Check the device's response and start a session."""
    from . import db

    domain, origin = site(host)
    with db.get_pool().connection() as conn:
        person = _decider(conn, person)
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"partyline.passkeys.{person}",))
        asked = conn.execute("""DELETE FROM passkey_challenges WHERE challenge = %s AND person = %s AND expires_at > now()
                                RETURNING *""", (_challenge_of(credential), person)).fetchone()
        if not asked:
            raise PermissionError("that confirmation was already used or took too long; try again")
        expected = {"credential": credential, "expected_challenge": webauthn.base64url_to_bytes(asked["challenge"]),
                    "expected_rp_id": domain, "expected_origin": origin, "require_user_verification": True}
        try:
            if asked["kind"] == "register":
                if listed(conn, person) and not asked["added_with_proof"]:
                    raise PermissionError("a passkey was set up in the meantime; confirm with that one")
                new = webauthn.verify_registration_response(**expected)
                conn.execute("""INSERT INTO passkeys (credential_id, person, public_key, sign_count, label, last_used_at)
                                VALUES (%s, %s, %s, %s, %s, now())""",
                             (bytes_to_base64url(new.credential_id), person, new.credential_public_key, new.sign_count,
                              (label or "").strip()[:100] or "Passkey"))
            else:
                key = conn.execute("SELECT * FROM passkeys WHERE credential_id = %s AND person = %s",
                                   (str(credential.get("id")), person)).fetchone()
                if not key:
                    raise PermissionError("that passkey is not one of yours")
                used = webauthn.verify_authentication_response(
                    **expected, credential_public_key=bytes(key["public_key"]),
                    credential_current_sign_count=key["sign_count"])
                conn.execute("UPDATE passkeys SET sign_count = %s, last_used_at = now() WHERE credential_id = %s",
                             (used.new_sign_count, key["credential_id"]))
        except WebAuthnException as exc:
            conn.commit()  # a failed attempt uses up its challenge
            raise PermissionError(f"the passkey was not accepted: {exc}")
        token = SESSION_PREFIX + secrets.token_urlsafe(32)
        conn.execute("DELETE FROM person_sessions WHERE expires_at < now()")
        row = conn.execute("""INSERT INTO person_sessions (token_hash, person, expires_at)
                              VALUES (%s, %s, now() + make_interval(hours => %s)) RETURNING expires_at""",
                           (_hash(token), person, SESSION_HOURS)).fetchone()
        conn.commit()
    return {"session": token, "expires_at": row["expires_at"], "registered": asked["kind"] == "register"}


def remove(person: str | None, credential_id: str, proof: str | None) -> dict:
    """Forget one passkey. All sessions end, since one of them may have come from it."""
    from . import db, deciders

    with db.get_pool().connection() as conn:
        person = _decider(conn, person)
        deciders.check_key(conn, person, proof)
        if not conn.execute("DELETE FROM passkeys WHERE credential_id = %s AND person = %s",
                            (credential_id, person)).rowcount:
            raise LookupError("that passkey is not one of yours")
        drop(conn, person)
        conn.commit()
    return people.me(person)
