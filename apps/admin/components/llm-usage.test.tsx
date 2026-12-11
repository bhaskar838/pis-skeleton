import type { Schemas } from "@dcs/api-client";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { budgetUse, failed, ms, share, usd, windowOf } from "@/lib/llm";

import { LlmUsage } from "./llm-usage";

type Overview = Schemas["LlmOverview"];

const usage = (calls: number, extra: Partial<Overview["totals"]> = {}): Overview["totals"] => ({
  calls,
  ok: calls,
  invalid: 0,
  refused: 0,
  errors: 0,
  tokens_in: 6000 * calls,
  tokens_out: 1000 * calls,
  cost_micros: 11_040 * calls,
  latency_p50_ms: 850,
  latency_p95_ms: 2400,
  ...extra,
});

const ORG = "6f1c2d3e-4a5b-4c6d-8e7f-9a0b1c2d3e4f";

const OVERVIEW: Overview = {
  days: 30,
  since: "2026-11-11T00:00:00Z",
  enabled: true,
  mapping_model: "zai.glm-5",
  monthly_budget_usd: 25,
  cache_days: 30,
  models: [
    { id: "zai.glm-5", name: "GLM 5", regions: ["ap-south-1", "eu-west-2"], selected: true },
    { id: "deepseek.v3.2", name: "DeepSeek V3.2", regions: ["ap-south-1"], selected: false },
  ],
  routes: [
    { region: "ap-south-1", region_name: "Mumbai", region_status: "active", model: "zai.glm-5", input_per_mtok: "1.2", output_per_mtok: "3.84", problem: null },
    {
      region: "ap-southeast-1",
      region_name: "Singapore",
      region_status: "planned",
      model: "zai.glm-5",
      input_per_mtok: null,
      output_per_mtok: null,
      problem: "zai.glm-5 has no in-region route in ap-southeast-1",
    },
  ],
  totals: usage(10, { ok: 8, invalid: 1, errors: 1 }),
  by_task: [{ task: "map_fields", prompt_version: "map_fields@v3", first_at: "2026-12-01T00:00:00Z", last_at: "2026-12-11T00:00:00Z", ...usage(10, { ok: 8, invalid: 1, errors: 1 }) }],
  by_provider: [{ provider: "bedrock", model: "zai.glm-5", region: "ap-south-1", ...usage(10, { errors: 1 }) }],
  by_tenant: [
    { org_id: ORG, tenant_id: "t_abcdefghij", name: "Kesari Traders", region: "ap-south-1", month_cost_micros: 26_000_000, ...usage(10) },
  ],
  recent_failures: [
    {
      ts: "2026-12-11T08:00:00Z",
      org_id: ORG,
      tenant_id: "t_abcdefghij",
      task: "map_fields",
      prompt_version: "map_fields@v3",
      provider: "bedrock",
      model: "zai.glm-5",
      region: "ap-south-1",
      attempt: 1,
      status: "error",
      error: "ThrottlingException",
    },
  ],
};

describe("the gateway's figures", () => {
  it("are formatted, never computed again", () => {
    expect(usd(11_040)).toBe("$0.0110");
    expect(usd(36_040_000)).toBe("$36.04");
    expect(share(1, 4)).toBe("25 %");
    expect(share(1, 0)).toBe("—");
    expect(budgetUse(26_000_000, 25)).toEqual({ text: "104 %", over: true });
    expect(budgetUse(1_000_000, 0)).toEqual({ text: "—", over: false });
    expect(ms(850)).toBe("850 ms");
    expect(ms(2400)).toBe("2.4 s");
    expect(ms(null)).toBe("—");
    expect(failed({ invalid: 1, refused: 2, errors: 3 })).toBe(6);
    expect([windowOf("7"), windowOf("90"), windowOf("12"), windowOf(undefined)]).toEqual([7, 90, 30, 30]);
  });
});

describe("M-11", () => {
  it("shows the settings, the routes, the prompts, the tenants and the failures", () => {
    render(<LlmUsage data={OVERVIEW} />);
    expect(screen.getByText("GLM 5")).toBeInTheDocument();
    expect(screen.getByText("On")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "30 days" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByText("20 %")).toBeInTheDocument(); // 2 of 10 calls did not answer
    const routes = screen.getByRole("table", { name: "Routes by region" });
    expect(within(routes).getByText("$1.2 / $3.84")).toBeInTheDocument();
    expect(within(routes).getByText(/no in-region route in ap-southeast-1/)).toBeInTheDocument();
    const tasks = screen.getByRole("table", { name: "By task and prompt version" });
    expect(within(tasks).getByText("map_fields@v3")).toBeInTheDocument();
    expect(within(tasks).getByText("2 (20 %)")).toBeInTheDocument();
    const tenants = screen.getByRole("table", { name: "By tenant" });
    expect(within(tenants).getByRole("link", { name: "Kesari Traders" })).toHaveAttribute("href", `/tenants/${ORG}`);
    expect(within(tenants).getByText("104 %")).toBeInTheDocument(); // over the month's budget
    const failures = screen.getByRole("table", { name: "Recent calls that did not answer" });
    expect(within(failures).getByText("ThrottlingException")).toBeInTheDocument();
  });

  it("says when nothing was called and the switch is off", () => {
    render(
      <LlmUsage
        data={{ ...OVERVIEW, days: 7, enabled: false, cache_days: 0, totals: usage(0), by_task: [], by_provider: [], by_tenant: [], recent_failures: [] }}
      />,
    );
    expect(screen.getByText("Off: templates and rules only")).toBeInTheDocument();
    expect(screen.getByText("not cached")).toBeInTheDocument();
    expect(screen.getByText("No calls in this window.")).toBeInTheDocument();
    expect(screen.getByText("None in this window.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "7 days" })).toHaveAttribute("aria-current", "page");
  });
});
