import { describe, expect, it } from "vitest";
import { matching, questionQuery, waitingOn } from "./questionList";

describe("questionQuery", () => {
  it("sends state and paging for the list, and neither for the counts", () => {
    const f = { state: "open" as const, waitingOn: " bob ", search: "a&b" };
    expect(questionQuery(f, { limit: 25, offset: 50 })).toBe("waiting_on=bob&q=a%26b&state=open&limit=25&offset=50");
    expect(questionQuery(f)).toBe("waiting_on=bob&q=a%26b");
  });

  it("omits blank filters and the 'all' state, which the API would refuse", () => {
    expect(questionQuery({ state: "all", waitingOn: " ", search: "" }, { limit: 25, offset: 0 })).toBe("limit=25&offset=0");
  });
});

describe("matching", () => {
  const counts = { open: 3, answered: 2, withdrawn: 1 };
  it("uses the selected state's count, or all of them", () => {
    expect(matching(counts, "answered")).toBe(2);
    expect(matching(counts, "all")).toBe(6);
  });
});

describe("waitingOn", () => {
  it("names each person once, and says so when nobody in particular was asked", () => {
    expect(waitingOn({ waiting_on: "bob", mentions: ["bob", "ann"] })).toBe("bob, ann");
    expect(waitingOn({ waiting_on: null, mentions: [] })).toBe("anyone");
    expect(waitingOn({ waiting_on: null, mentions: ["a", "b", "c", "d", "e"] })).toBe("a, b, c +2");
  });
});
