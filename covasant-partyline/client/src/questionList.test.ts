import { describe, expect, it } from "vitest";
import {
  age, answerBody, cannotAnswer, choices, issueUrl, matching, NO_FILTERS, NO_QUESTIONS, parseOptions, questionQuery, waitingOn,
} from "./questionList";
import { samePerson } from "./sender";

describe("questionQuery", () => {
  it("sends state and paging for the list, and neither for the counts", () => {
    const f = { ...NO_FILTERS, view: "mine" as const, search: "a&b", askedBy: " ann " };
    expect(questionQuery(f, " bob ", { limit: 25, offset: 50 }))
      .toBe("waiting_on=bob&asked_by=ann&q=a%26b&state=open&limit=25&offset=50");
    expect(questionQuery(f, "bob")).toBe("waiting_on=bob&asked_by=ann&q=a%26b");
    expect(questionQuery({ ...NO_FILTERS, view: "decisions" }, "bob")).toBe("needs_decision=true");
  });

  it("omits blank filters and the 'all' state, which the API would refuse", () => {
    expect(questionQuery({ ...NO_FILTERS, state: "all", askedBy: " " }, "", { limit: 25, offset: 0 })).toBe("limit=25&offset=0");
  });
});

describe("matching", () => {
  it("uses the selected state's count, or all of them", () => {
    const counts = { ...NO_QUESTIONS, open: 3, answered: 2, withdrawn: 1, needs_decision: 3 };
    expect(matching(counts, "answered")).toBe(2);
    expect(matching(counts, "all")).toBe(6);
  });
});

describe("waitingOn", () => {
  const q = { waiting_on: null, mentions: [], needs_decision: false };
  it("names each person once, and says so when nobody in particular was asked", () => {
    expect(waitingOn({ ...q, waiting_on: "bob", mentions: ["bob", "ann"] })).toBe("bob, ann");
    expect(waitingOn(q)).toBe("anyone");
    expect(waitingOn({ ...q, mentions: ["a", "b", "c", "d", "e"] })).toBe("a, b, c +2");
    expect(waitingOn({ ...q, mentions: ["a"], needs_decision: true })).toBe("a decision maker");
  });
});

describe("answering", () => {
  const full = { options: ["Yes", "No"], recommendation: "Yes" };
  const plain = { options: [], recommendation: "Do it" };
  it("sends the option's number, with a note only when there is one", () => {
    expect(answerBody(full, 1, " ")).toEqual({ choice: 2 });
    expect(answerBody(full, 0, " after 5 ")).toEqual({ choice: 1, answer: "after 5" });
    expect(answerBody(full, null, " neither ")).toEqual({ answer: "neither" });
  });
  it("offers a plain message's recommendation as a button, sent as text", () => {
    expect(choices(plain)).toEqual(["Do it"]);
    expect(answerBody(plain, 0, "soon")).toEqual({ answer: "Do it\n\nsoon" });
    expect(choices({ options: [], recommendation: null })).toEqual([]);
  });
  it("says why someone cannot answer", () => {
    expect(cannotAnswer({ needs_decision: false }, "", [], null)).toMatch(/You are/);
    expect(cannotAnswer({ needs_decision: false }, "ann", ["bob"], null)).toBe("");
    expect(cannotAnswer({ needs_decision: true }, "ann", ["bob"], "ann")).toMatch(/bob/);
    expect(cannotAnswer({ needs_decision: true }, "ann", [], "ann")).toMatch(/Nobody/);
    expect(cannotAnswer({ needs_decision: true }, " bob ", ["bob"], "bob")).toBe("");
  });
  it("asks only a decision maker for a key, and only while it is missing", () => {
    expect(cannotAnswer({ needs_decision: false }, "bob", ["bob"], "ann")).toMatch(/signed in as ann/);
    expect(cannotAnswer({ needs_decision: true }, "bob", ["bob"], null)).toMatch(/cannot verify/);
  });
});

it("reads options one per line", () => expect(parseOptions(" a \n\n b\n")).toEqual(["a", "b"]));

it("links only a real issue reference", () => {
  expect(issueUrl("o/r.x#12")).toBe("https://github.com/o/r.x/issues/12");
  expect(issueUrl("javascript:alert(1)")).toBeNull();
  expect(issueUrl(null)).toBeNull();
});

it("shows age coarsely", () => {
  const now = Date.parse("2026-01-03T00:00:00Z");
  expect([age("2026-01-02T23:59:40Z", now), age("2026-01-02T23:15:00Z", now), age("2026-01-02T00:00:00Z", now), age("2025-12-30T00:00:00Z", now), age(null)])
    .toEqual(["just now", "45m", "24h", "4d", ""]);
});

it("treats a person's other names as the person, and leaves any other name alone", () => {
  const as = (current: string) => samePerson(current, "ann@x.com", ["human_ann", "Ann Lee"]);
  expect([as(""), as("human_ann"), as(" ann lee "), as("Ann@X.com"), as("bob")]).toEqual(["ann@x.com", "ann@x.com", "ann@x.com", "ann@x.com", "bob"]);
});
