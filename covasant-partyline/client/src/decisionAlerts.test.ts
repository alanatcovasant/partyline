import { describe as group, expect, it } from "vitest";
import { describe, newDecisions, putTo } from "./decisionAlerts";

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
