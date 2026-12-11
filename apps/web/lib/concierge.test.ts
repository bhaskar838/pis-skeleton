import { describe, expect, it } from "vitest";

import { HELP_REASONS, isHelpReason, isOpen, reasonText, statusText } from "./concierge";

describe("concierge requests", () => {
  it("knows the reasons a person may give, and nothing else", () => {
    expect(Object.keys(HELP_REASONS)).toEqual(["wrong_entity", "fields", "dry_run", "other"]);
    expect(isHelpReason("fields")).toBe(true);
    expect(isHelpReason("toString")).toBe(false);
    expect(isHelpReason("my invoice 123 is wrong")).toBe(false);
    expect(isHelpReason(undefined)).toBe(false);
  });

  it("reads a status and a reason", () => {
    expect(statusText("in_progress")).toBe("The DCS team is on it");
    expect(statusText("someday")).toBe("someday");
    expect(reasonText("dry_run")).toBe("The dry run fails and I can't see why");
    expect(reasonText(null)).toBe("—");
    expect(reasonText("constructor")).toBe("—");
  });

  it("treats a resolved or closed request as final", () => {
    expect(["open", "in_progress", "waiting_tenant"].map((status) => isOpen({ status }))).toEqual([true, true, true]);
    expect(["resolved", "closed"].map((status) => isOpen({ status }))).toEqual([false, false]);
  });
});
