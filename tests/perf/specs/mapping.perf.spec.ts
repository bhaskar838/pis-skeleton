/**
 * P2-T16: the Workbench's live dry run through the customer's own pages (Phase 2 acceptance criterion 3: "a live
 * dry-run in under 3 s for 1,000 rows"). A new customer keeps its books in rupees and uploads a workbook of 1,000
 * return requests, the E2E's shape (`b_kesari_naturals/returns.csv`) made longer. Its mapping waits for a person
 * (the request date has no time of day), and D-03's dry run over the first 1,000 rows is timed from the click to the
 * answer on the page: the page's server action, control-api, the transform worker's `dry-run` queue and back, and the
 * preview from data-api. Five runs, each on a freshly loaded page; the first also warms the worker. The median must
 * be under 3 s. Timings are written to tests/perf/results/.
 */
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test } from "@playwright/test";

import { acceptDpa, chooseFile, setBooksCurrency, signUpCustomer, xlsx } from "../../e2e/specs/helpers";

const HERE = dirname(fileURLToPath(import.meta.url));
const STATE = join(HERE, "..", "test-results", ".auth", "mapping.json");
const RESULTS = join(HERE, "..", "results");
const FILE = "returns_1000.xlsx";
const SHEET = "Returns";
const ROWS = 1000;
const RUNS = 5;
const WITHIN_MS = 3000; // Phase 2 acceptance criterion 3
const timings: Record<string, number | number[] | string> = { started_at: new Date().toISOString(), rows: ROWS };

const REASONS = ["Size chota hai", "packaging damaged tha", "Allergy ho gayi", "Wrong item", "Late delivery"];
const MODES = ["Original", "Bank transfer", "Store credit"];
const SKUS = ["KN-KUM-30", "KN-ALO-100", "KN-ONI-200", "KN-NEE-50"];

/** The returns sheet: a header and ROWS rows, the same every run. */
function returns(): string[][] {
  const rows = [["Return ID", "Order ID", "SKU", "Reason", "Refund Mode", "Refund Amount", "Requested On"]];
  for (let i = 0; i < ROWS; i++) {
    const day = new Date(Date.UTC(2025, 0, 1) + (i % 365) * 86_400_000);
    const date = `${String(day.getUTCDate()).padStart(2, "0")}/${String(day.getUTCMonth() + 1).padStart(2, "0")}/${day.getUTCFullYear()}`;
    rows.push([
      `RT${String(i).padStart(5, "0")}`,
      `#${1000 + (i % 400)}`,
      SKUS[i % SKUS.length],
      REASONS[i % REASONS.length],
      MODES[i % MODES.length],
      `${300 + ((i * 37) % 1700)}.00`,
      date,
    ]);
  }
  return rows;
}

test.describe.configure({ mode: "serial" });

test("a new customer signs up, keeps its books in rupees and accepts the DPA", async ({ page }) => {
  await signUpCustomer(page, "Perf Returns", "perfmap");
  await setBooksCurrency(page, "INR");
  await acceptDpa(page);
  await page.context().storageState({ path: STATE });
});

test.describe("with the customer signed in", () => {
  test.use({ storageState: STATE });

  test("1,000 returns are uploaded, read and mapped", async ({ page }, testInfo) => {
    test.setTimeout(15 * 60_000);
    const file = testInfo.outputPath(FILE);
    writeFileSync(file, xlsx(SHEET, returns()));
    await page.goto("/sources/upload");
    await chooseFile(page, file);
    await expect(page.getByRole("row").filter({ hasText: FILE }).first().getByText("Ready", { exact: true })).toBeVisible({
      timeout: 8 * 60_000,
    });
    await page.goto("/studio/mapping");
    const link = page.getByRole("link", { name: SHEET, exact: true }).first();
    await expect(async () => {
      await page.reload();
      await expect(link).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 6 * 60_000, intervals: [5_000] });
  });

  test("D-03's live dry run of 1,000 rows answers in under 3 s from the click", async ({ page }) => {
    await page.goto("/studio/mapping");
    await page.getByRole("link", { name: SHEET, exact: true }).first().click();
    await expect(page).toHaveURL(/\/studio\/mapping\/[0-9a-f-]{36}/);
    const workbench = page.url();
    const runs: number[] = [];
    for (let run = 0; run < RUNS; run++) {
      await page.goto(workbench);
      const button = page.getByRole("button", { name: "Dry run" });
      await expect(button).toBeEnabled();
      const started = Date.now();
      await button.click();
      const outcome = page.getByText(/^Your mapping over the first 1,000 rows/);
      await expect(outcome).toBeVisible({ timeout: 60_000 });
      runs.push(Date.now() - started);
      console.log(`dry run ${run + 1}: ${runs.at(-1)} ms. ${await outcome.innerText()}`);
    }
    const sorted = [...runs].sort((a, b) => a - b);
    const median = sorted[Math.floor(sorted.length / 2)];
    Object.assign(timings, { dry_run_ms: runs, dry_run_median_ms: median });
    expect(median, `median of ${runs.join(", ")} ms`).toBeLessThan(WITHIN_MS);
  });
});

test.afterAll(() => {
  mkdirSync(RESULTS, { recursive: true });
  const name = `${String(timings.started_at).replace(/[:.]/g, "-")}-mapping.json`;
  writeFileSync(join(RESULTS, name), `${JSON.stringify(timings, null, 2)}\n`);
});
