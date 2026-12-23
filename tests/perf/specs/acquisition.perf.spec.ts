/**
 * P4-T13: the Acquisition Plan for a mixed list of tools through the customer's own pages (Phase 4 acceptance: "the
 * owner sees the full Acquisition Plan for a mixed list of tools in under 5 s"). A new customer lists the demo's tools
 * on O-02, picked in the catalog's search (Shopify, Razorpay, Meta Ads, Zoho Books), a misspelt one ("Zoho Bks"), one
 * the catalog does not know ("Dukaan") and a desktop one (TallyPrime). "Make my plan" is timed from the click to O-03
 * showing every tool: the page's server action, control-api's router (trigram matches, the model's suggestion for the
 * unknown names on the mapping worker, capped at 3 s), the plan stored and read back, and O-03 drawn. Five runs: the
 * first from the list just made (O-02 keeps no list until a plan is stored), each other from O-02 loaded afresh with the
 * stored plan's list; the first also warms the services. The median must be under 5 s. Timings are written to
 * tests/perf/results/.
 */
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test } from "@playwright/test";

import { acceptDpa, signUpCustomer } from "../../e2e/specs/helpers";

const HERE = dirname(fileURLToPath(import.meta.url));
const STATE = join(HERE, "..", "test-results", ".auth", "acquisition.json");
const RESULTS = join(HERE, "..", "results");
const PICKED = ["Shopify", "Razorpay", "Meta Ads", "Zoho Books", "TallyPrime"];
const TYPED = ["Zoho Bks", "Dukaan"];
const TOOLS = PICKED.length + TYPED.length;
const RUNS = 5;
const WITHIN_MS = 5000; // Phase 4 acceptance criterion
const timings: Record<string, number | number[] | string> = { started_at: new Date().toISOString(), tools: TOOLS };

test.describe.configure({ mode: "serial" });

test("a new customer signs up and accepts the DPA", async ({ page }) => {
  await signUpCustomer(page, "Perf Kesari Naturals", "perfplan");
  await acceptDpa(page);
  await page.context().storageState({ path: STATE });
});

test.describe("with the customer signed in", () => {
  test.use({ storageState: STATE });

  test("O-02 lists a mixed list of tools, and O-03 shows the whole plan in under 5 s from the click", async ({ page }) => {
    await page.goto("/onboarding/tools");
    for (const name of PICKED) {
      await page.getByLabel("Find a tool").fill(name);
      await page.getByRole("button", { name: "Search", exact: true }).click();
      const add = page.getByRole("list", { name: "Found" }).getByRole("button", { name: `Add ${name}`, exact: true });
      await expect(add).toBeVisible({ timeout: 15_000 });
      await add.click();
    }
    for (const name of TYPED) {
      await page.getByLabel("Not listed? Type its name").fill(name);
      await page.getByRole("button", { name: "Add it" }).click();
    }
    const listed = page.getByRole("list", { name: "Your tools" }).getByRole("listitem");
    await expect(listed).toHaveCount(TOOLS);

    const runs: number[] = [];
    for (let run = 0; run < RUNS; run++) {
      if (run > 0) {
        await page.goto("/onboarding/tools");
        await expect(listed).toHaveCount(TOOLS);
      }
      const button = page.getByRole("button", { name: "Make my plan" });
      await expect(button).toBeEnabled();
      const started = Date.now();
      await button.click();
      await expect(page).toHaveURL(/\/onboarding\/plan$/, { timeout: 30_000 });
      await expect(page.locator("article")).toHaveCount(TOOLS, { timeout: 30_000 });
      runs.push(Date.now() - started);
      console.log(`plan ${run + 1}: ${runs.at(-1)} ms`);
    }
    const sorted = [...runs].sort((a, b) => a - b);
    const median = sorted[Math.floor(sorted.length / 2)];
    Object.assign(timings, { plan_ms: runs, plan_median_ms: median });
    expect(median, `median of ${runs.join(", ")} ms`).toBeLessThan(WITHIN_MS);
  });
});

test.afterAll(() => {
  mkdirSync(RESULTS, { recursive: true });
  const name = `${String(timings.started_at).replace(/[:.]/g, "-")}-acquisition.json`;
  writeFileSync(join(RESULTS, name), `${JSON.stringify(timings, null, 2)}\n`);
});
