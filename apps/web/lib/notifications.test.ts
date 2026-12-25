import { describe, expect, it } from "vitest";

import { notificationTitle, TITLES } from "./notifications";

// control_api/notifications.py's EVENT_TYPES: every type the API sends has words here.
const SENT = [
  "tenant.provisioned",
  "member.joined",
  "member.role_changed",
  "member.removed",
  "toolkit.minutes_alert",
  "toolkit.minutes_spent",
  "source.needs_reauth",
  "source.stale",
  "source.host_key_changed",
  "bridge.offline",
  "bridge.revoked",
];

describe("notificationTitle", () => {
  it("words every type the API sends", () => {
    for (const type of SENT) expect(notificationTitle(type)).not.toBe(type);
    expect(Object.keys(TITLES).sort()).toEqual([...SENT].sort());
  });

  it("shows an unknown type as its name", () => {
    expect(notificationTitle("something.new")).toBe("something.new");
  });
});
