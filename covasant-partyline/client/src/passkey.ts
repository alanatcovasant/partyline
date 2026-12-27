/** Confirming that the signed-in person is here, with a fingerprint, face or PIN. See app/passkeys.py. */
import { explainPostFailure } from "./sender";

export const PROOF_HEADER = "X-Partyline-Decision-Key";
export type Passkey = { id: string; label: string; created_at: string; last_used_at: string | null };
export type Session = { session: string; expires_at: string };

const slot = (person: string) => `partyline.session.${person}`;

export function toBytes(text: string): Uint8Array<ArrayBuffer> {
  const raw = atob(text.replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}

export function toText(buffer: ArrayBuffer): string {
  return btoa(String.fromCharCode(...new Uint8Array(buffer))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/** A stored session that is still good for at least a minute, else null. */
export function usable(stored: string | null, now = Date.now()): string | null {
  try {
    const s = JSON.parse(stored ?? "") as Session;
    return new Date(s.expires_at).getTime() - now > 60000 ? s.session : null;
  } catch {
    return null;
  }
}

export const currentSession = (person: string) => usable(localStorage.getItem(slot(person)));
export const forgetSession = (person: string) => localStorage.removeItem(slot(person));

/** Decision keys that earlier versions kept in this browser; nothing here needs them any more. */
export function forgetOldKeys() {
  Object.keys(localStorage).filter((k) => k.startsWith("partyline.decisionKey.")).forEach((k) => localStorage.removeItem(k));
}

async function send(path: string, body: object, proof: string | null) {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (proof) headers[PROOF_HEADER] = proof;
  const r = await fetch(path, { method: "POST", headers, body: JSON.stringify(body) });
  if (!r.ok) throw new Error(await explainPostFailure(r));
  return r.json();
}

function deviceName(): string {
  const ua = navigator.userAgent;
  const os = [["Windows", /Windows/], ["iPhone", /iPhone/], ["iPad", /iPad/], ["Android", /Android/], ["Mac", /Mac/], ["Linux", /Linux/]] as const;
  return os.find(([, pattern]) => pattern.test(ua))?.[0] ?? "Passkey";
}

const descriptors = (list?: { id: string; type: "public-key" }[]) => list?.map((c) => ({ id: toBytes(c.id), type: c.type }));

async function gesture(kind: string, o: any): Promise<object> {
  const publicKey = { ...o, challenge: toBytes(o.challenge) };
  const made = (kind === "register"
    ? await navigator.credentials.create({ publicKey: {
        ...publicKey, user: { ...o.user, id: toBytes(o.user.id) }, excludeCredentials: descriptors(o.excludeCredentials) } })
    : await navigator.credentials.get({ publicKey: { ...publicKey, allowCredentials: descriptors(o.allowCredentials) } })
  ) as PublicKeyCredential;
  const r = made.response as AuthenticatorAttestationResponse & AuthenticatorAssertionResponse;
  const response = kind === "register"
    ? { clientDataJSON: toText(r.clientDataJSON), attestationObject: toText(r.attestationObject) }
    : { clientDataJSON: toText(r.clientDataJSON), authenticatorData: toText(r.authenticatorData), signature: toText(r.signature) };
  return { id: made.id, rawId: toText(made.rawId), type: made.type, response };
}

/** Ask for the gesture and keep the session it gives. The first time, this also sets the passkey up. */
export async function confirmPresence(person: string, add = false): Promise<string> {
  if (!window.PublicKeyCredential) throw new Error("This browser does not support passkeys. Use a current Edge, Chrome, Safari or Firefox.");
  const { kind, options } = await send("/api/passkeys/start", { add }, add ? currentSession(person) : null);
  let credential: object;
  try {
    credential = await gesture(kind, options);
  } catch (e) {
    const name = e instanceof DOMException ? e.name : "";
    if (name === "NotAllowedError") throw new Error("Not confirmed, so nothing was sent. Try again when you are ready.");
    if (name === "InvalidStateError") throw new Error("This device already has your passkey.");
    throw e;
  }
  const session: Session = await send("/api/passkeys/finish", { credential, label: deviceName() }, null);
  localStorage.setItem(slot(person), JSON.stringify(session));
  return session.session;
}

/** Send something only this person may do, asking for their passkey when there is no session yet. */
export async function provenFetch(person: string, url: string, init: RequestInit): Promise<Response> {
  const attempt = (proof: string) => fetch(url, { ...init, headers: { ...init.headers, [PROOF_HEADER]: proof } });
  const kept = currentSession(person);
  if (kept) {
    const r = await attempt(kept);
    if (r.status !== 403) return r;
    forgetSession(person); // ended on the server, for example because a passkey was removed
  }
  return attempt(await confirmPresence(person));
}
