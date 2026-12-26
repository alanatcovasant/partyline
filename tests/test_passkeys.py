"""Passkeys (#142): a person's gesture replaces the pasted key, and nothing short of the gesture does."""
import hashlib
import json
import os

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import bytes_to_base64url as b64

from test_deciders import HEADER, d  # noqa: F401  (fixture)
from test_people import _grant, p  # noqa: F401  (fixture)
from test_questions import q  # noqa: F401  (fixture)

SITE = "https://partyline.example"  # DATABRICKS_APP_URL in the on_databricks fixture


class Device:
    """A software authenticator: what Windows Hello does, without the finger."""

    def __init__(self):
        self.key, self.id, self.count = ec.generate_private_key(ec.SECP256R1()), os.urandom(16), 0

    def respond(self, begun, origin=SITE, domain="partyline.example", verified=True):
        kind, options = begun["kind"], begun["options"]
        client = json.dumps({"type": "webauthn.create" if kind == "register" else "webauthn.get",
                             "challenge": options["challenge"], "origin": origin, "crossOrigin": False}).encode()
        self.count += 1
        flags = 0x01 | (0x04 if verified else 0) | (0x40 if kind == "register" else 0)
        data = hashlib.sha256(domain.encode()).digest() + bytes([flags]) + self.count.to_bytes(4, "big")
        out = {"clientDataJSON": b64(client)}
        if kind == "register":
            n = self.key.public_key().public_numbers()
            cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
            data += bytes(16) + len(self.id).to_bytes(2, "big") + self.id + cose
            out["attestationObject"] = b64(cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": data}))
        else:
            out["authenticatorData"] = b64(data)
            out["signature"] = b64(self.key.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256())))
        return {"id": b64(self.id), "rawId": b64(self.id), "type": "public-key", "response": out}


@pytest.fixture()
async def k(p):  # noqa: F811
    from app import db

    await p.client.post("/api/agents", json={"agent_id": p.email, "owner": "t", "repo": "dashboard"})
    p.key, p.device = _grant(p.email), Device()

    async def call(path, body, email=p.email, proof=None, expect=200):
        headers = {**({"X-Forwarded-Email": email} if email else {}), **({HEADER: proof} if proof else {})}
        r = await p.client.post(f"/api/passkeys/{path}", json=body, headers=headers)
        assert r.status_code == expect, r.text
        return r.json()

    async def confirm(device=p.device, expect=200, proof=None, add=False, **how):
        begun = await call("start", {"add": add}, proof=proof)
        return await call("finish", {"credential": device.respond(begun, **how), "label": "Test"}, expect=expect)

    p.call, p.confirm = call, confirm
    yield p
    with db.get_pool().connection() as conn:
        for table in ("passkeys", "passkey_challenges", "person_sessions"):
            conn.execute(f"DELETE FROM {table} WHERE person = %s", (p.email,))
        conn.commit()


@pytest.mark.anyio
async def test_a_gesture_is_all_a_person_needs(k):
    first = await k.confirm()
    assert first["registered"]
    asked = await k.ask(needs_decision=True)
    assert (await k.answer(asked["id"], k.email)).status_code == 403
    assert (await k.answer(asked["id"], k.email, first["session"])).status_code == 200
    again = await k.confirm()                                      # the next browser session
    assert not again["registered"] and again["session"] != first["session"]
    await k.link(key=again["session"])                             # and it links names too


@pytest.mark.anyio
@pytest.mark.parametrize("how", [{"origin": "https://evil.example"}, {"domain": "evil.example"}, {"verified": False}])
async def test_a_response_for_another_site_or_without_the_person_is_refused(k, how):
    await k.confirm(expect=403, **how)                             # when setting up
    await k.confirm()
    await k.confirm(expect=403, **how)                             # and when confirming


@pytest.mark.anyio
async def test_another_device_and_a_replay_are_refused(k):
    await k.confirm()
    await k.confirm(Device(), expect=403)
    thief = Device()
    thief.id = k.device.id                                         # knows the id but not the private key
    await k.confirm(thief, expect=403)
    begun = await k.call("start", {})
    response = {"credential": k.device.respond(begun)}
    await k.call("finish", response)
    await k.call("finish", response, expect=403)


@pytest.mark.anyio
async def test_a_second_passkey_needs_proof_and_a_race_cannot_add_one(k):
    from app import db

    racing = await k.call("start", {})                             # asked for before any passkey existed
    session = (await k.confirm())["session"]
    await k.call("finish", {"credential": Device().respond(racing)}, expect=403)
    await k.call("start", {"add": True}, expect=403)
    await k.confirm(Device(), add=True, proof=session)
    me = (await k.client.get("/api/people/me", headers={"X-Forwarded-Email": k.email})).json()
    assert [x["label"] for x in me["passkeys"]] == ["Test", "Test"]
    gone, headers = {"id": b64(k.device.id)}, {"X-Forwarded-Email": k.email}
    assert (await k.client.delete("/api/passkeys", params=gone, headers=headers)).status_code == 403
    r = await k.client.delete("/api/passkeys", params=gone, headers={**headers, HEADER: session})
    assert r.status_code == 200 and len(r.json()["passkeys"]) == 1
    with db.get_pool().connection() as conn:                       # removing one ends every session
        assert not conn.execute("SELECT 1 FROM person_sessions WHERE person = %s", (k.email,)).fetchone()


@pytest.mark.anyio
async def test_sessions_belong_to_one_person_and_end(k):
    from app import db, deciders

    session = (await k.confirm())["session"]
    asked = await k.ask(needs_decision=True)
    assert (await k.answer(asked["id"], k.boss, session)).status_code == 403
    with db.get_pool().connection() as conn:
        conn.execute("UPDATE person_sessions SET expires_at = now() WHERE person = %s", (k.email,))
        conn.commit()
    r = await k.answer(asked["id"], k.email, session)
    assert r.status_code == 403 and "expired" in r.text
    session = (await k.confirm())["session"]
    with db.get_pool().connection() as conn:
        deciders.revoke(conn, k.email)
        deciders.grant(conn, k.email)
        conn.commit()
    assert (await k.answer(asked["id"], k.email, session)).status_code == 403
    assert (await k.call("start", {}))["kind"] == "register"       # revoking forgets the passkeys


@pytest.mark.anyio
async def test_only_a_signed_in_decision_maker_can_start(k):
    await k.call("start", {}, email=None, expect=403)
    await k.call("start", {}, email="someone@x.com", expect=403)


@pytest.mark.anyio
async def test_junk_is_refused_without_an_error(k):
    for credential in ({}, {"response": {}}, {"response": {"clientDataJSON": "!!"}}, {"response": {"clientDataJSON": b64(b"[1]")}}):
        await k.call("finish", {"credential": credential}, expect=409)
    for damage in ({"attestationObject": "AAAA"}, {"attestationObject": b64(cbor2.dumps({}))}, {"attestationObject": 5}, {"attestationObject": None}):
        good = Device().respond(await k.call("start", {}))
        good["response"].update(damage)
        await k.call("finish", {"credential": good}, expect=403)


def test_the_site_is_configured_and_never_taken_from_a_remote_request():
    from app.passkeys import site

    assert site("evil.example", {"PARTYLINE_PUBLIC_URL": "https://line.example/"}) == ("line.example", "https://line.example")
    assert site("localhost:8000", {}) == ("localhost", "http://localhost:8000")
    with pytest.raises(ValueError, match="PARTYLINE_PUBLIC_URL"):
        site("evil.example", {})
