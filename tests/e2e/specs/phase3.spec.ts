/**
 * Phase 3 E2E (SPEC §13 P3, plan P3-T16 and P3-T8b2): "fresh tenant: upload corpus files → mapping → DRP →
 * assessment → activate → run → revenue chart".
 *
 *  - Staff import two tools by digest in M-09 (pushed and signed by `scripts/push_tools.sh`, whose output lines are
 *    `E2E_TOOLS_FILE`), wait for each one's contract test to pass in the sandbox and publish it: Revenue by Month (a
 *    reference tool) and the block showcase (`tests/e2e/tools/showcase`, the contract's example result).
 *  - A new customer, books in rupees, sees Revenue by Month locked in T-01: it has no invoices yet.
 *  - It uploads the corpus's Zoho Books invoices (`b_kesari_naturals/zoho_books_invoices.csv`: 45 invoices in rupees,
 *    pounds and dollars, October to December 2025). The mapping step (in dev and CI, the rules alone) maps each row
 *    to an invoice, its customer and its line, and leaves it to a person: in D-03 the owner gives the invoice its
 *    total and currency, dry-runs, saves version 2 and accepts it. D-07 counts 45, and the new DRP asks for an
 *    assessment: T-01 now offers Revenue by Month, and the change since the last assessment says so.
 *  - The owner activates it and runs it from T-04; T-05 draws the revenue chart, December's figure as the file's
 *    rupee invoices give it (an amount in another currency has no base amount until a rate source, P2-Q1).
 *  - The showcase, activated as an add-on and run, is T-05 drawing every block type: a visual snapshot of each.
 */
import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test, type Page } from "@playwright/test";

import { acceptDpa, chooseFile, setBooksCurrency, signUpCustomer, staffContext } from "./helpers";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const STATE = "test-results/.auth/phase3.json";
const TOOLS_FILE = process.env.E2E_TOOLS_FILE ?? "tools.jsonl";
const FILE = join(ROOT, "fixtures/corpus/b_kesari_naturals/zoho_books_invoices.csv");
const UPLOAD = "zoho_books_invoices.csv";
// A CSV holds one table, which the Data Studio names "data".
const DATASET = "data";

interface Pushed {
  repository: string;
  digest: string;
}
const PUSHED: Pushed[] = existsSync(TOOLS_FILE)
  ? readFileSync(TOOLS_FILE, "utf8")
      .split(/\r?\n/)
      .filter((line) => line.trim())
      .map((line) => JSON.parse(line) as Pushed)
  : [];

const REVENUE = { id: "ref.revenue_by_month", version: "0.1.0", name: /^Revenue by Month$/i };
const SHOWCASE = { id: "e2e.showcase", version: "0.1.0", name: /^Block Showcase$/i };

// The owner's two fields in D-03: each row is one invoice of one item, so its item total is the invoice's total.
const CURRENCY = 'upper(trim(col("Currency Code")))';
const TOTAL = `to_minor(parse_amount(col("Item Total"), "en_IN"), ${CURRENCY})`;

// The file's invoices, one per row. Only an amount in the base currency has a base amount (ADR-0058; other
// currencies wait for a rate source, P2-Q1), so December's revenue is its rupee invoices', in paise.
const INVOICES = csv(readFileSync(FILE, "utf8"));
const DECEMBER_MINOR = INVOICES.filter((r) => r["Invoice Date"].startsWith("2025-12") && r["Currency Code"] === "INR")
  .map((r) => Math.round(Number(r["Item Total"]) * 100))
  .reduce((a, b) => a + b, 0);
const rupees = (minor: number) => new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" }).format(minor / 100);

const BLOCKS = [
  "kpi",
  "kpi_group",
  "timeseries",
  "chart",
  "table",
  "segment_list",
  "forecast",
  "anomaly_list",
  "recommendation",
  "narrative",
  "action_proposal",
];

test.describe.configure({ mode: "serial" });

test("staff import, contract-test and publish Revenue by Month and the block showcase (M-09)", async ({ browser }) => {
  test.setTimeout(20 * 60_000); // each contract test runs the tool's cases in the sandbox
  test.skip(!PUSHED.length, `no ${TOOLS_FILE}: run scripts/push_tools.sh localhost:5000 tests/e2e/tools/showcase first`);
  const ctx = await staffContext(browser);
  const staff = await ctx.newPage();
  for (const tool of [REVENUE, SHOWCASE]) {
    const pushed = PUSHED.find((p) => p.repository === `tools/${tool.id}`);
    expect(pushed, `${tool.id} in ${TOOLS_FILE}`).toBeDefined();
    const page = `/tools/${encodeURIComponent(tool.id)}/${tool.version}`;
    await staff.goto("/tools");
    await staff.getByLabel("Repository").fill(pushed!.repository);
    await staff.getByLabel("Digest").fill(pushed!.digest);
    await staff.getByRole("button", { name: "Import" }).click();
    await expect(async () => {
      expect(staff.url().endsWith(page) || (await staff.getByText(/imported already/).isVisible())).toBe(true);
    }).toPass({ timeout: 60_000 });
    await staff.goto(page);

    // Its contract test starts on its own; Publish is offered once it passed (ADR-0111, ADR-0112).
    const publish = staff.getByRole("button", { name: "Publish" });
    const published = staff.getByText("Published", { exact: true }).first();
    await expect(async () => {
      await staff.reload();
      await expect(publish.or(published)).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 15 * 60_000, intervals: [5_000] });
    if (await publish.isVisible()) await publish.click();
    await expect(published).toBeVisible({ timeout: 30_000 });
  }
  await ctx.close();
});

test("a new customer signs up, keeps its books in rupees and accepts the DPA", async ({ page }) => {
  await signUpCustomer(page, "Kesari Naturals Books", "phase3");
  await setBooksCurrency(page, "INR");
  await acceptDpa(page);
  await page.context().storageState({ path: STATE });
});

test.describe("with the customer signed in", () => {
  test.use({ storageState: STATE });

  test("T-01 before any data: Revenue by Month is locked, and says what unlocks it", async ({ page }) => {
    test.setTimeout(5 * 60_000);
    const revenue = page.getByRole("article", { name: REVENUE.name });
    await expect(async () => {
      await page.goto("/toolkit/recommendation");
      await expect(revenue).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 4 * 60_000, intervals: [5_000] });
    await expect(revenue.getByRole("list", { name: /What unlocks/ })).toBeVisible();
    await expect(revenue.getByRole("button")).toHaveCount(0);
  });

  test("the Zoho Books invoices are uploaded and mapped, and D-04 asks the owner to review the version", async ({
    page,
  }) => {
    test.setTimeout(15 * 60_000); // the mapping worker loads its embedding model on its first dataset
    await page.goto("/sources/upload");
    await chooseFile(page, FILE);
    const row = page.getByRole("row").filter({ hasText: UPLOAD }).first();
    await expect(row.getByText("Ready", { exact: true })).toBeVisible({ timeout: 8 * 60_000 });

    await page.goto("/studio/reviews");
    const item = reviewItem(page);
    await expect(async () => {
      await page.reload();
      await expect(item).toHaveCount(1, { timeout: 2_000 });
    }).toPass({ timeout: 6 * 60_000, intervals: [5_000] });
    await expect(item).toContainText("v1");
    await expect(item).toContainText("invoice");
  });

  test("D-03: the owner gives each invoice its total and currency, and accepts version 2; D-07 counts 45", async ({
    page,
  }) => {
    test.setTimeout(10 * 60_000);
    await page.goto("/studio/reviews");
    await reviewItem(page).getByRole("link", { name: DATASET, exact: true }).click();
    await expect(page).toHaveURL(/\/studio\/mapping\/[0-9a-f-]{36}/);
    await expect(page.getByLabel("Column to field links").locator(".react-flow__node").first()).toBeVisible();
    for (const [field, expression] of [
      ["total_minor", TOTAL],
      ["currency", CURRENCY],
    ]) {
      await page.locator("#add-field").selectOption(field);
      await page.getByLabel(`Expression for ${field}`).click();
      await page.keyboard.insertText(expression);
    }
    await page.getByRole("button", { name: "Dry run" }).click();
    await expect(page.getByText(/^Your mapping over the first/)).toBeVisible({ timeout: 2 * 60_000 });
    await expect(page.getByRole("button", { name: "Dry run" })).toBeEnabled({ timeout: 60_000 });
    await page.getByRole("button", { name: "Save as a new version" }).click();
    const versions = page.getByRole("navigation", { name: "Versions" });
    await expect(versions.getByRole("link", { name: /v2/ })).toBeVisible({ timeout: 60_000 });
    await page.goto(page.url().replace(/\?.*$/, "") + "?version=2");
    await page.getByRole("button", { name: "Accept version 2" }).click();
    await expect(versions.getByRole("link", { name: /v2/ })).toContainText("Live", { timeout: 60_000 });

    await expect(async () => {
      expect(await invoiceCount(page)).toBe(INVOICES.length);
    }).toPass({ timeout: 5 * 60_000, intervals: [5_000] });
  });

  test("the new DRP is assessed: T-01 offers Revenue by Month, says what changed, and the owner activates it", async ({
    page,
  }) => {
    test.setTimeout(8 * 60_000);
    const revenue = page.getByRole("article", { name: REVENUE.name });
    const activate = revenue.getByRole("button", { name: /^Activate/ });
    await expect(async () => {
      await page.goto("/toolkit/recommendation");
      await expect(activate).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 6 * 60_000, intervals: [5_000] });
    await expect(page.getByRole("list", { name: "Changes since the last assessment" })).toContainText(/Revenue by Month/i);
    await activate.click();
    await expect(said(page, /^Revenue by Month is in your toolkit/)).toBeVisible({ timeout: 30_000 });

    const showcase = page.getByRole("article", { name: SHOWCASE.name });
    await showcase.getByRole("button", { name: /^Activate/ }).click(); // an add-on, free for now in dev
    await expect(said(page, /^Block Showcase is in your toolkit/)).toBeVisible({ timeout: 30_000 });
  });

  test("T-04 runs Revenue by Month and T-05 draws the revenue chart", async ({ page }) => {
    test.setTimeout(10 * 60_000);
    await page.goto("/toolkit/mine");
    const revenue = page.getByRole("article", { name: REVENUE.name });
    await revenue.getByRole("button", { name: "Run now…" }).click();
    await page.getByRole("form", { name: /^Run Revenue by Month$/i }).getByRole("button", { name: "Run" }).click();
    await page.waitForURL(/\/toolkit\/tools\/ref\.revenue_by_month\/runs\/[^/]+$/, { timeout: 60_000 });
    await expect(page.getByText("Succeeded", { exact: true }).first()).toBeVisible({ timeout: 8 * 60_000 });

    const chart = page.locator('[data-block="timeseries"]');
    await expect(chart.getByTestId("vega-chart").locator("svg, canvas").first()).toBeVisible({ timeout: 30_000 });
    await chart.getByText("Show the figures").click();
    const december = chart.getByRole("row").filter({ hasText: "2025-12" });
    await expect(december).toContainText(rupees(DECEMBER_MINOR));
    await expect(page.locator('[data-block="kpi"]')).toBeVisible();
  });

  test("T-05 draws every block type of the contract's example (visual snapshots)", async ({ page }) => {
    test.setTimeout(10 * 60_000);
    await page.goto("/toolkit/mine");
    await page.getByRole("article", { name: SHOWCASE.name }).getByRole("button", { name: "Run now" }).click();
    await page.waitForURL(/\/toolkit\/tools\/e2e\.showcase\/runs\/[^/]+$/, { timeout: 60_000 });
    await expect(page.getByText("Succeeded", { exact: true }).first()).toBeVisible({ timeout: 8 * 60_000 });
    for (const chart of await page.getByTestId("vega-chart").all()) {
      await expect(chart.locator("svg, canvas").first()).toBeVisible({ timeout: 30_000 });
    }
    await page.evaluate(() => document.fonts.ready);
    for (const type of BLOCKS) {
      const block = page.locator(`[data-block="${type}"]`).first();
      await block.scrollIntoViewIfNeeded();
      // Times are relative ("2 minutes ago") and the proposal's controls depend on who looks: masked.
      await expect(block, `the ${type} block`).toHaveScreenshot(`${type}.png`, {
        mask: [page.locator("time")],
        animations: "disabled",
        maxDiffPixelRatio: 0.01,
      });
    }
  });
});

/** The notice an action left (the navigation's badges are statuses too). */
function said(page: Page, text: RegExp) {
  return page.getByRole("status").filter({ hasText: text });
}

/** D-07's count of invoices (the Invoice row of the entity list), or null while it has none. */
async function invoiceCount(page: Page): Promise<number | null> {
  await page.goto("/studio/model");
  const entity = page.getByRole("table", { name: "Entities" }).getByRole("row").filter({
    has: page.getByRole("link", { name: "Invoice", exact: true }),
  });
  if (!(await entity.count())) return null;
  const text = (await entity.getByRole("cell").nth(2).innerText()).replace(/[^0-9]/g, "");
  return text ? Number(text) : null;
}

/** D-04's item for the dataset's version. */
function reviewItem(page: Page) {
  return page
    .getByRole("table", { name: "Review items" })
    .getByRole("row")
    .filter({ has: page.getByRole("link", { name: DATASET, exact: true }) });
}

/** A CSV's rows by header: quoted cells may hold commas ("Lata, Samra and Pingle") and doubled quotes. */
function csv(source: string): Record<string, string>[] {
  const lines = source.trimEnd().split(/\r?\n/).map((line) => {
    const cells: string[] = [];
    let cell = "";
    let quoted = false;
    for (let i = 0; i < line.length; i++) {
      const c = line[i];
      if (quoted && c === '"' && line[i + 1] === '"') {
        cell += '"';
        i++;
      } else if (c === '"') {
        quoted = !quoted;
      } else if (c === "," && !quoted) {
        cells.push(cell);
        cell = "";
      } else {
        cell += c;
      }
    }
    return [...cells, cell];
  });
  const [header, ...rows] = lines;
  return rows.map((row) => Object.fromEntries(header.map((name, i) => [name, row[i] ?? ""])));
}
