import type { BusinessProfileOptions, Consent, ConsentRecord, Org } from "@dcs/api-client";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ConsentForm, llmTitle, retentionValue } from "./onboarding/consent-form";
import { BusinessProfileForm, fiscalChoices, groupIndustries } from "./onboarding/profile-form";

const OPTIONS: BusinessProfileOptions = {
  industries: [
    { code: "retail.kirana", label: "Kirana and general store", group: "Retail" },
    { code: "retail.pharmacy", label: "Pharmacy and chemist", group: "Retail" },
    { code: "health.clinic", label: "Clinic or polyclinic", group: "Health and wellness" },
    { code: "other", label: "Something else", group: "Other" },
  ],
  business_models: [{ code: "product_retail", label: "Selling products", group: null }],
  customer_types: [{ code: "B2C", label: "Consumers", group: null }],
  size_bands: [{ code: "1-10", label: "1 to 10", group: null }],
  channels: [{ code: "walk_in", label: "Walk-in shop", group: null }],
  goals: [
    { code: "inventory", label: "Know my stock", group: null },
    { code: "cash", label: "See my cash", group: null },
    { code: "customers", label: "Keep customers coming back", group: null },
  ],
  max_goals: 2,
};

function org(profile: Record<string, unknown> = {}): Org {
  return {
    id: "o1",
    tenant_id: "t1",
    name: "Acme Traders",
    slug: "acme-traders",
    country: "IN",
    region: "in",
    status: "active",
    plan_id: null,
    business_profile: profile,
    profile_version: 1,
    created_at: "2026-12-01T10:00:00Z",
  };
}

const action = vi.fn(async () => ({ ok: true as const }));

describe("groupIndustries", () => {
  it("keeps the contract's order under each heading", () => {
    const groups = groupIndustries(OPTIONS.industries);
    expect(groups.map(([g]) => g)).toEqual(["Retail", "Health and wellness", "Other"]);
    expect(groups[0]?.[1].map((o) => o.code)).toEqual(["retail.kirana", "retail.pharmacy"]);
  });

  it("narrows by label or heading but keeps the chosen industry", () => {
    expect(groupIndustries(OPTIONS.industries, "KIRANA").flatMap(([, o]) => o.map((x) => x.code))).toEqual(["retail.kirana"]);
    expect(groupIndustries(OPTIONS.industries, "health").map(([g]) => g)).toEqual(["Health and wellness"]);
    const kept = groupIndustries(OPTIONS.industries, "clinic", "retail.kirana");
    expect(kept.flatMap(([, o]) => o.map((x) => x.code))).toEqual(["retail.kirana", "health.clinic"]);
    expect(groupIndustries(OPTIONS.industries, "spaceship")).toEqual([]);
  });
});

describe("fiscalChoices", () => {
  it("offers the 1st of each month", () => {
    const choices = fiscalChoices();
    expect(choices).toHaveLength(12);
    expect(choices[3]).toEqual({ value: "04-01", label: "1 April" });
  });

  it("keeps a stored day other than the 1st", () => {
    expect(fiscalChoices("04-01")).toHaveLength(12);
    expect(fiscalChoices("07-15").at(-1)).toEqual({ value: "07-15", label: "15 July" });
  });
});

describe("BusinessProfileForm", () => {
  it("in onboarding: no name field, a skip link and the next step", () => {
    const { container } = render(
      <BusinessProfileForm org={org()} options={OPTIONS} canEdit action={action} next="/onboarding/consent" />,
    );
    expect(screen.queryByLabelText("Organisation name")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Skip for now" })).toHaveAttribute("href", "/onboarding/consent");
    expect(screen.getByRole("button", { name: "Save and continue" })).toBeInTheDocument();
    expect(container.querySelector('input[name="next"]')).toHaveValue("/onboarding/consent");
  });

  it("in settings: shows the name and region and the saved profile", () => {
    render(
      <BusinessProfileForm
        org={org({ industry: "health.clinic", channels: ["walk_in"], goals: ["cash"] })}
        options={OPTIONS}
        canEdit
        action={action}
      />,
    );
    expect(screen.getByLabelText("Organisation name")).toHaveValue("Acme Traders");
    expect(screen.getByRole("combobox", { name: "What does your business do?" })).toHaveValue("health.clinic");
    expect(screen.getByRole("checkbox", { name: "Walk-in shop" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "See my cash" })).toBeChecked();
    expect(screen.getByRole("button", { name: "Save profile" })).toBeInTheDocument();
  });

  it("searches industries and tells when nothing matches", () => {
    render(<BusinessProfileForm org={org()} options={OPTIONS} canEdit action={action} />);
    const search = screen.getByLabelText("Search industries");
    fireEvent.change(search, { target: { value: "pharm" } });
    const select = screen.getByRole("combobox", { name: "What does your business do?" });
    expect(within(select).getAllByRole("option").map((o) => o.getAttribute("value"))).toEqual(["", "retail.pharmacy"]);
    fireEvent.change(search, { target: { value: "spaceship" } });
    expect(screen.getByText(/Nothing matches/)).toBeInTheDocument();
  });

  it("caps the goals at max_goals", () => {
    render(<BusinessProfileForm org={org()} options={OPTIONS} canEdit action={action} />);
    fireEvent.click(screen.getByRole("checkbox", { name: "Know my stock" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "See my cash" }));
    expect(screen.getByRole("checkbox", { name: "Keep customers coming back" })).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: "See my cash" }));
    expect(screen.getByRole("checkbox", { name: "Keep customers coming back" })).toBeEnabled();
  });

  it("is read-only without org:write", () => {
    render(<BusinessProfileForm org={org()} options={OPTIONS} canEdit={false} action={action} />);
    expect(screen.getByText(/Only owners and admins can change it/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save profile" })).not.toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Walk-in shop" })).toBeDisabled();
  });
});

function record(extra: Partial<ConsentRecord> = {}): ConsentRecord {
  return {
    id: "c1",
    purpose: "data_processing",
    version: "2026-12-01",
    details: { dpa_version: "2026-12-01" },
    granted_by: "u1",
    granted_by_email: "owner@acme.test",
    granted_at: "2026-12-02T09:30:00Z",
    ...extra,
  };
}

function consent(extra: Partial<Consent> = {}): Consent {
  return {
    dpa: { version: "2026-12-01", url: "https://dcs.test/dpa" },
    records: [],
    accepted: false,
    accepted_version: null,
    needs_review: true,
    llm_mode: "masked",
    retention_landing_days: null,
    raw_lock_days: 30,
    ...extra,
  };
}

describe("consent helpers", () => {
  it("maps stored retention days to the radio choice", () => {
    expect(retentionValue(null)).toBe("keep");
    expect(retentionValue(undefined)).toBe("keep");
    expect(retentionValue(90)).toBe("90");
    expect(retentionValue(365)).toBe("365");
    expect(retentionValue(30)).toBe("keep");
  });

  it("names the AI modes", () => {
    expect(llmTitle("masked")).toBe("Masked samples (recommended)");
    expect(llmTitle("off")).toBe("No AI");
  });
});

describe("ConsentForm", () => {
  it("before acceptance: explains the block and asks the owner to accept", () => {
    const { container } = render(
      <ConsentForm consent={consent()} orgName="Acme Traders" canEdit action={action} next="/sources/upload" />,
    );
    expect(screen.getByText("Not accepted yet")).toBeInTheDocument();
    expect(screen.getByText(/No files can be sent until an owner accepts/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Read the agreement/ })).toHaveAttribute("href", "https://dcs.test/dpa");
    expect(screen.getByRole("checkbox", { name: /I accept the data processing agreement \(version 2026-12-01\)/ })).not.toBeChecked();
    expect(screen.getByRole("radio", { name: /Masked samples/ })).toBeChecked();
    expect(screen.getByRole("radio", { name: "Until we delete them" })).toBeChecked();
    expect(screen.getByRole("button", { name: "Accept and continue" })).toBeInTheDocument();
    expect(container.querySelector('input[name="dpa_version"]')).toHaveValue("2026-12-01");
    expect(container.querySelector('input[name="next"]')).toHaveValue("/sources/upload");
    expect(screen.getByText(/at least 30 days/)).toBeInTheDocument();
  });

  it("after acceptance: shows who accepted and the saved choices", () => {
    render(
      <ConsentForm
        consent={consent({
          accepted: true,
          accepted_version: "2026-12-01",
          needs_review: false,
          records: [record()],
          llm_mode: "off",
          retention_landing_days: 365,
        })}
        orgName="Acme Traders"
        canEdit
        action={action}
      />,
    );
    expect(screen.getByText("Accepted")).toBeInTheDocument();
    expect(screen.getByTestId("accepted-by")).toHaveTextContent("Version 2026-12-01 accepted by owner@acme.test on");
    expect(screen.getByRole("radio", { name: /No AI/ })).toBeChecked();
    expect(screen.getByRole("radio", { name: "1 year after they are processed" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: /I accept/ })).toBeChecked();
    expect(screen.queryByText(/No files can be sent/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
  });

  it("a new version: asks for review and keeps files flowing meanwhile", () => {
    render(
      <ConsentForm
        consent={consent({
          dpa: { version: "2027-01-01", url: null },
          accepted: true,
          accepted_version: "2026-12-01",
          needs_review: true,
          records: [record()],
        })}
        orgName="Acme Traders"
        canEdit
        action={action}
      />,
    );
    expect(screen.getByText("New version to review")).toBeInTheDocument();
    expect(screen.getByText(/Version 2027-01-01 replaces the version 2026-12-01 you accepted/)).toBeInTheDocument();
    expect(screen.getByText(/not published yet/)).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: /version 2027-01-01/ })).not.toBeChecked();
  });

  it("read-only for members who are not owners", () => {
    render(<ConsentForm consent={consent()} orgName="Acme Traders" canEdit={false} action={action} />);
    expect(screen.getByText(/Only an owner of Acme Traders can accept/)).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /I accept/ })).not.toBeInTheDocument();
    expect(screen.getByRole("radio", { name: /Masked samples/ })).toBeDisabled();
  });
});
