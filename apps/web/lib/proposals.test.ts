import type { RunActionProposal } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import { approvalText, approvedByMe, decisionLine, mayComment, mayDecide, namesOf, offers, personName } from "./proposals";

const ME = "u-me";
const ASHA = "u-asha";

function proposal(changes: Partial<RunActionProposal> = {}): RunActionProposal {
  return {
    id: "0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f99",
    key: "ap_1",
    title: "Send reminders",
    governance_level: 1,
    status: "open",
    proposal: {},
    created_at: "2026-12-16T09:00:00Z",
    decided_at: null,
    approvals: 0,
    approvals_needed: 1,
    decisions: [],
    ...changes,
  };
}

describe("Deciding about action proposals (P3-T8c1)", () => {
  it("lets level 0-1 be decided with the basic permission and 2 and above with the elevated one", () => {
    const analyst = { basic: true, elevated: false };
    const admin = { basic: true, elevated: true };
    expect([0, 1, 2, 3, 4].map((n) => mayDecide(n, analyst))).toEqual([true, true, false, false, false]);
    expect([0, 1, 2, 3, 4].map((n) => mayDecide(n, admin))).toEqual([true, true, true, true, true]);
    expect(mayDecide(0, { basic: false, elevated: false })).toBe(false);
    expect([mayComment(analyst), mayComment({ basic: false, elevated: false })]).toEqual([true, false]);
  });

  it("says how many approvals a level-4 proposal still waits for", () => {
    expect(approvalText(proposal())).toBeNull();
    expect(approvalText(proposal({ governance_level: 4, approvals: 1, approvals_needed: 2 }))).toBe("1 of 2 approvals");
    expect(approvalText(proposal({ governance_level: 4, approvals: 2, approvals_needed: 2, status: "approved" }))).toBeNull();
  });

  it("names people: You, a member by name for those who read the team, else a colleague", () => {
    const d = { me: ME, names: namesOf([{ user_id: ASHA, name: " Asha ", email: "a@x.test" }, { user_id: "u-b", name: null, email: "b@x.test" }]) };
    expect([personName(ME, d), personName(ASHA, d), personName("u-b", d), personName("u-z", d)]).toEqual([
      "You",
      "Asha",
      "b@x.test",
      "A colleague",
    ]);
    const at = "2026-12-16T09:05:00Z";
    expect(decisionLine({ decision: "approve", decided_by: ASHA, comment: null, decided_at: at }, d)).toBe("Approved by Asha");
    expect(decisionLine({ decision: "reject", decided_by: ME, comment: "no", decided_at: at }, d)).toBe("Rejected by You");
    expect(decisionLine({ decision: "comment", decided_by: "u-z", comment: "hm", decided_at: at }, d)).toBe("Comment by A colleague");
  });

  it("offers approve and reject on an open proposal of an allowed level, and a second approval only to another person", () => {
    const admin = { basic: true, elevated: true, me: ME, names: {} };
    expect(offers(proposal(), admin)).toEqual({ approve: true, reject: true, comment: true, secondNeeded: false });
    expect(offers(proposal({ status: "approved" }), admin)).toEqual({ approve: false, reject: false, comment: true, secondNeeded: false });
    expect(offers(proposal({ governance_level: 3 }), { ...admin, elevated: false })).toMatchObject({ approve: false, reject: false });
    const mine = proposal({
      governance_level: 4,
      decisions: [{ decision: "approve", decided_by: ME, comment: null, decided_at: "2026-12-16T09:05:00Z" }],
    });
    expect(approvedByMe(mine, ME)).toBe(true);
    expect(offers(mine, admin)).toEqual({ approve: false, reject: true, comment: true, secondNeeded: true });
    expect(offers(mine, { ...admin, me: ASHA })).toMatchObject({ approve: true, secondNeeded: false });
    expect(offers(proposal(), { basic: false, elevated: false, me: ME, names: {} })).toEqual({
      approve: false,
      reject: false,
      comment: false,
      secondNeeded: false,
    });
  });
});
