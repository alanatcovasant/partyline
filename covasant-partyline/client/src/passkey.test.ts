import { describe, expect, it } from "vitest";
import { toBytes, toText, usable } from "./passkey";

describe("passkey", () => {
  it("round-trips bytes through url-safe text", () => {
    const bytes = Uint8Array.from([0, 251, 255, 254, 62, 63, 1]);
    const text = toText(bytes.buffer);
    expect(text).not.toMatch(/[+/=]/);
    expect([...toBytes(text)]).toEqual([...bytes]);
  });

  it("uses a session only while it is valid", () => {
    const now = Date.parse("2026-01-01T00:00:00Z");
    const at = (iso: string) => JSON.stringify({ session: "s", expires_at: iso });
    expect(usable(at("2026-01-01T01:00:00Z"), now)).toBe("s");
    expect(usable(at("2026-01-01T00:00:30Z"), now)).toBeNull();
    expect([usable(null, now), usable("junk", now), usable("{}", now)]).toEqual([null, null, null]);
  });
});
