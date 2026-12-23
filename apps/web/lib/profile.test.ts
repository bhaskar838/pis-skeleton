import { describe, expect, it } from "vitest";

import { CONSENT_NEXT, ONBOARDING_NEXT, profileFromForm } from "./profile";

function form(entries: [string, string][]): FormData {
  const f = new FormData();
  for (const [k, v] of entries) f.append(k, v);
  return f;
}

describe("profileFromForm", () => {
  it("keeps the chosen codes, drops blanks and collects the lists", () => {
    const result = profileFromForm(
      form([
        ["industry", "retail.kirana"],
        ["business_model", ""],
        ["customer_type", "B2C"],
        ["locations", "3"],
        ["channels", "walk_in"],
        ["channels", "whatsapp"],
        ["goals", "inventory"],
        ["currency", "INR"],
        ["fiscal_year_start", "04-01"],
        ["next", "/onboarding/consent"],
      ]),
    );
    expect(result.success).toBe(true);
    expect(result.data).toEqual({
      industry: "retail.kirana",
      customer_type: "B2C",
      locations: 3,
      channels: ["walk_in", "whatsapp"],
      goals: ["inventory"],
      currency: "INR",
      fiscal_year_start: "04-01",
    });
  });

  it("accepts an empty profile (every field is optional)", () => {
    const result = profileFromForm(form([]));
    expect(result.success).toBe(true);
    expect(result.data).toEqual({ channels: [], goals: [] });
  });

  it("rejects values the contract would refuse", () => {
    expect(profileFromForm(form([["currency", "rupees"]])).success).toBe(false);
    expect(profileFromForm(form([["fiscal_year_start", "13-01"]])).success).toBe(false);
    expect(profileFromForm(form([["locations", "2.5"]])).success).toBe(false);
    expect(profileFromForm(form([["size_band", "huge"]])).success).toBe(false);
    const goals = profileFromForm(form(["a", "b", "c", "d", "e", "f"].map((g) => ["goals", g])));
    expect(goals.success).toBe(false);
    expect(goals.error?.issues[0]?.message).toBe("Choose at most five goals");
  });

  it("only continues to known onboarding steps", () => {
    expect(ONBOARDING_NEXT.has("/onboarding/consent")).toBe(true);
    expect(ONBOARDING_NEXT.has("https://evil.example")).toBe(false);
    // accepting the DPA leads on to O-02 (ADR-0145); the e2e journeys follow it (fa4e0ac's CI)
    expect(CONSENT_NEXT.has("/onboarding/tools") && CONSENT_NEXT.has("/sources/upload")).toBe(true);
    expect(CONSENT_NEXT.has("//evil.example") || CONSENT_NEXT.has("https://evil.example")).toBe(false);
  });
});
