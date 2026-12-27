import { describe as group, expect, it } from "vitest";
import { describe, newDecisions, putTo, relevant } from "./decisionAlerts";
import type { Question } from "./questionList";

const q = (id: number) => ({ id, question: `Q${id}?`, asker: "bob" });

group("newDecisions", () => {
  it("does not announce what was already waiting at the first look", () => {
    expect(newDecisions(null, [q(1), q(2)])).toEqual([]);
    expect(newDecisions(new Set(), [q(1)])).toEqual([q(1)]);
  });
  it("announces only what is new, not what stayed or was answered", () => {
    expect(newDecisions(new Set([1, 2]), [q(2), q(3)])).toEqual([q(3)]);
    expect(newDecisions(new Set([1, 2]), [q(2)])).toEqual([]);
  });
});

it("alerts a person under any of their names, and not for a decision put to someone else", () => {
  const me = ["ann@x.com", "Human_Ann"];
  expect(putTo({ waiting_on: "human_ann", mentions: [] }, me)).toBe(true);
  expect(putTo({ waiting_on: null, mentions: ["bob", "ann@x.com"] }, me)).toBe(true);
  expect(putTo({ waiting_on: "bob", mentions: [] }, me)).toBe(false);
});

it("describes one decision in full and several in one notification", () => {
  expect(describe([q(7)])).toEqual({ title: "Partyline needs your decision", body: "Q7?\nAsked by bob", tag: "partyline-decision-7" });
  expect(describe([q(9), q(8)])).toEqual({ title: "Partyline needs 2 decisions from you", body: "• Q9?\n• Q8?", tag: "partyline-decision-9" });
});

group("a question about an issue assigned to me", () => {
  const about = (id: number, change: Partial<Question>) =>
    ({ ...q(id), waiting_on: null, mentions: [], needs_decision: false, addressed_to: "anyone", assignees: ["Ann@x.com"], ...change }) as Question;
  const alerted = (...open: Question[]) => relevant(open, ["ann@x.com"]).map((x) => [x.id, x.mine]);

  it("alerts to a decision or an open call, but not to agents asking each other", () => {
    expect(alerted(about(1, { needs_decision: true, addressed_to: "decision_makers", mentions: ["bob"] }), about(2, {}),
      about(3, { addressed_to: "agents", waiting_on: "bob" }), about(4, { assignees: [] }))).toEqual([[1, false], [2, false]]);
  });
  it("keeps a decision put to me a decision", () => {
    expect(alerted(about(5, { needs_decision: true, addressed_to: "decision_makers", mentions: ["ann@x.com"] }))).toEqual([[5, true]]);
  });
  it("says it is about my issue, not that I must decide", () => {
    expect(describe([{ ...q(2), mine: false }]).title).toBe("A question about an issue assigned to you");
    expect(describe([{ ...q(2), mine: false }, { ...q(3), mine: true }]).title).toBe("2 Partyline questions concern you");
  });
});
