import { describe as group, expect, it } from "vitest";
import { describe, proofOf } from "./Roles";

group("roles", () => {
  it("says what a change does", () => {
    expect(describe({ action: "grant", role: "admin", seat: "ann" })).toBe("Make ann an admin");
    expect(describe({ action: "revoke", role: "decision_maker", seat: "ann" })).toBe("Take the role decision maker from ann");
    expect(describe({ action: "reset_passkeys", role: null, seat: "ann" })).toBe("Forget the passkeys of ann");
    expect(describe({ action: "link_github", role: null, seat: "ann", github_login: "octo" })).toBe("Link the GitHub login octo to ann");
  });

  it("says how a seat proves its role, or that it cannot yet", () => {
    expect(proofOf({ person: true, passkeys: 2, has_key: true })).toBe("2 passkeys and key");
    expect(proofOf({ person: true, passkeys: 0, has_key: false })).toMatch(/first use/);
    expect(proofOf({ person: false, passkeys: 0, has_key: false })).toMatch(/new-key/);
  });
});
