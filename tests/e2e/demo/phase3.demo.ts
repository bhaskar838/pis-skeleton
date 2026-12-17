/**
 * Phase 3 demo script (SPEC §13 P3, plan §5): "Northwind Fitness" → the toolkit shows `ref.revenue_by_month` and
 * `ref.customer_count` as Primary, `ref.top_products` as Locked ("connect your POS / sales data"). Run it → chart.
 * Approve a `ref.action` proposal (level 2) → stored, not executed. Not part of the E2E suite:
 * `pnpm --filter @dcs/e2e demo` against a fresh stack with the tools pushed (`scripts/push_tools.sh localhost:5000 >
 * tools.jsonl`) and E2E_STAFF_PASSWORD set (the staff setup runs first). Screenshots go to docs/phases/assets/P3/;
 * what each page said is printed.
 * - **Staff** import and publish five reference tools in M-09, each after its contract test passed in the sandbox.
 * - **Northwind Fitness** signs up as a gym with memberships, to grow sales and keep members, books in rupees. It
 *   uploads the corpus's `members.xlsx` (three branch sheets: members, who are its customers, and their memberships)
 *   and `razorpay_payments.csv` (its revenue: a gym has payments, not invoices; Phase 3 question 2). The owner
 *   accepts each version in D-03 and completes the payments' where the rules left a field out.
 * - **T-01** after the load's assessment: Revenue by Month and New Customers by Month are primary, Top Products is
 *   locked until sales data arrives (Shopify, a POS ...), Example Proposal and Data Health are add-ons.
 * - **T-04 → T-05:** Revenue by Month runs and draws the money received by month. Example Proposal runs at level 2;
 *   the owner approves its proposal, which is stored with the decision and never carried out.
 */
import { mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test, type Page } from "@playwright/test";

import {
  acceptDpa,
  acceptVersion,
  chooseFile,
  linkSummary,
  openWorkbench,
  publishTool,
  pushedTools,
  signUpCustomer,
  staffContext,
} from "../specs/helpers";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const SHOTS = join(ROOT, "docs", "phases", "assets", "P3");
const STATE = "test-results/.auth/demo3.json";
const FILES = ["members.xlsx", "razorpay_payments.csv"].map((f) => join(ROOT, "fixtures/corpus/a_northwind_fitness", f));
const BRANCHES = ["Koramangala", "Indiranagar", "HSR Layout"];
// A CSV holds one table, which the Data Studio names "data".
const PAYMENTS = "data";
// What the owner gives a payment in D-03 when the rules' draft leaves it out (Razorpay's export: amounts in rupees
// with a currency column, times as day/month/year in India).
const PAYMENT_FIELDS: [string, string][] = [
  ["amount_minor", 'to_minor(parse_amount(col("amount"), "en_IN"), upper(trim(col("currency"))))'],
  ["currency", 'upper(trim(col("currency")))'],
  ["paid_at", 'parse_datetime(col("created_at"), "%d/%m/%Y %H:%M:%S", "Asia/Kolkata")'],
];
const TOOLS = ["ref.revenue_by_month", "ref.customer_count", "ref.top_products", "ref.action", "ref.data_health"];
const REVENUE = "Revenue by Month";
const CUSTOMERS = "New Customers by Month";
const PRODUCTS = "Top Products";
const PROPOSAL = "Example Proposal";

test.use({ viewport: { width: 1440, height: 900 } });
test.describe.configure({ mode: "serial" });

test("staff import, contract-test and publish five reference tools (M-09)", async ({ browser }) => {
  test.setTimeout(40 * 60_000); // five contract tests in the sandbox, one after another
  const pushed = pushedTools();
  test.skip(!pushed.length, "no tools.jsonl: run scripts/push_tools.sh localhost:5000 > tests/e2e/tools.jsonl first");
  mkdirSync(SHOTS, { recursive: true });
  const ctx = await staffContext(browser);
  const staff = await ctx.newPage();
  await staff.setViewportSize({ width: 1440, height: 900 });
  for (const id of TOOLS) await publishTool(staff, pushed, id, "0.1.0");
  await staff.goto("/tools");
  await staff.screenshot({ path: join(SHOTS, "01-m09-tools-published.png"), fullPage: true });
  await ctx.close();
});

test("Northwind Fitness signs up: a gym with memberships, books in rupees", async ({ page }) => {
  test.setTimeout(5 * 60_000);
  mkdirSync(SHOTS, { recursive: true });
  await signUpCustomer(page, "Northwind Fitness", "demo3");
  await page.goto("/onboarding/profile");
  await page.locator("#industry").selectOption("wellness.gym");
  await page.locator("#business_model").selectOption("subscription");
  await page.getByRole("checkbox", { name: "Grow sales" }).check();
  await page.getByRole("checkbox", { name: "Keep customers coming back" }).check();
  await page.getByLabel("Currency of your books").selectOption("INR");
  await page.getByRole("button", { name: "Save and continue" }).click();
  await expect(page).toHaveURL(/\/onboarding\/consent$/, { timeout: 30_000 });
  await acceptDpa(page);
  await page.context().storageState({ path: STATE });
});

test.describe("as Northwind's owner", () => {
  test.use({ storageState: STATE });

  test("members and Razorpay payments are uploaded, reviewed in D-03 and loaded", async ({ page }) => {
    test.setTimeout(30 * 60_000);
    await page.goto("/sources/upload");
    await chooseFile(page, FILES);
    for (const name of ["members.xlsx", "razorpay_payments.csv"]) {
      const row = page.getByRole("row").filter({ hasText: name }).first();
      await expect(row.getByText("Ready", { exact: true })).toBeVisible({ timeout: 15 * 60_000 });
    }

    await page.goto("/studio/reviews");
    const items = page.getByRole("table", { name: "Review items" }).getByRole("row");
    await expect(async () => {
      await page.reload();
      for (const name of [...BRANCHES, PAYMENTS]) {
        await expect(items.filter({ has: page.getByRole("link", { name, exact: true }) })).toHaveCount(1, {
          timeout: 2_000,
        });
      }
    }).toPass({ timeout: 15 * 60_000, intervals: [10_000] });
    await page.screenshot({ path: join(SHOTS, "02-review-queue.png"), fullPage: true });

    for (const branch of BRANCHES) {
      await openWorkbench(page, branch);
      console.log(`D-03 ${branch}: ${await linkSummary(page)}`);
      await acceptVersion(page, 1);
    }

    await openWorkbench(page, PAYMENTS);
    console.log(`D-03 payments, the rules' draft: ${await linkSummary(page)}`);
    const added: string[] = [];
    for (const [field, expression] of PAYMENT_FIELDS) {
      if (!(await page.locator(`#add-field option[value="${field}"]`).count())) continue; // linked already
      await page.locator("#add-field").selectOption(field);
      await page.getByLabel(`Expression for ${field}`).click();
      await page.keyboard.insertText(expression);
      added.push(field);
    }
    let live = 1;
    if (added.length) {
      console.log(`D-03 payments: the owner adds ${added.join(", ")}`);
      await page.getByRole("button", { name: "Dry run" }).click();
      const outcome = page.getByText(/^Your mapping over the first/);
      await expect(outcome).toBeVisible({ timeout: 2 * 60_000 });
      console.log(`D-03 dry run: ${await outcome.innerText()}`);
      await expect(page.getByRole("button", { name: "Dry run" })).toBeEnabled({ timeout: 60_000 });
      await page.screenshot({ path: join(SHOTS, "03-payments-workbench.png"), fullPage: true });
      await page.getByRole("button", { name: "Save as a new version" }).click();
      const versions = page.getByRole("navigation", { name: "Versions" });
      await expect(versions.getByRole("link", { name: /v2/ })).toBeVisible({ timeout: 60_000 });
      await page.goto(page.url().replace(/\?.*$/, "") + "?version=2");
      live = 2;
    } else {
      await page.screenshot({ path: join(SHOTS, "03-payments-workbench.png"), fullPage: true });
    }
    await acceptVersion(page, live);

    await page.goto("/studio/model");
    const entities = page.getByRole("table", { name: "Entities" });
    await expect(async () => {
      await page.reload();
      for (const label of ["Party", "Membership", "Payment"]) {
        const row = entities.getByRole("row").filter({ has: page.getByRole("link", { name: label, exact: true }) });
        await expect(row.getByRole("cell").nth(2)).not.toHaveText("0", { timeout: 2_000 });
      }
    }).toPass({ timeout: 10 * 60_000, intervals: [10_000] });
    console.log(`D-07: ${await counts(page)}`);
  });

  test("T-01: Revenue by Month and New Customers by Month are primary, Top Products is locked", async ({ page }) => {
    test.setTimeout(10 * 60_000);
    const revenue = page.getByRole("article", { name: REVENUE });
    await expect(async () => {
      await page.goto("/toolkit/recommendation");
      await expect(revenue.getByRole("button", { name: /^Activate/ })).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 8 * 60_000, intervals: [10_000] });
    const section = (title: string) => page.getByRole("region", { name: title });
    await expect(section("Primary tools").getByRole("article", { name: REVENUE })).toBeVisible();
    await expect(section("Primary tools").getByRole("article", { name: CUSTOMERS })).toBeVisible();
    const products = section("Locked").getByRole("article", { name: PRODUCTS });
    await expect(products).toBeVisible();
    await expect(products.getByRole("list", { name: `What unlocks ${PRODUCTS}` })).toContainText(/Shopify/);
    await expect(section("Add-ons").getByRole("article", { name: PROPOSAL })).toBeVisible();
    await page.screenshot({ path: join(SHOTS, "04-toolkit-recommendation.png"), fullPage: true });
    for (const title of ["Primary tools", "Add-ons", "Locked", "Not for this business"]) {
      const names = await section(title).getByRole("article").evaluateAll((els) => els.map((e) => e.ariaLabel));
      console.log(`T-01 ${title}: ${names.join(", ") || "none"}`);
    }
    console.log(`T-01 ${PRODUCTS}: ${(await products.innerText()).replace(/\s+/g, " ")}`);

    for (const name of [REVENUE, CUSTOMERS, PROPOSAL]) {
      await page.getByRole("article", { name }).getByRole("button", { name: /^Activate/ }).click();
      await expect(said(page, new RegExp(`^${name} is in your toolkit`))).toBeVisible({ timeout: 30_000 });
    }
  });

  test("T-04 runs Revenue by Month, and T-05 draws the money received by month", async ({ page }) => {
    test.setTimeout(10 * 60_000);
    await runFromMyTools(page, REVENUE);
    await page.waitForURL(/\/toolkit\/tools\/ref\.revenue_by_month\/runs\/[^/]+$/, { timeout: 60_000 });
    await expect(page.getByText("Succeeded", { exact: true }).first()).toBeVisible({ timeout: 8 * 60_000 });
    const chart = page.locator('[data-block="timeseries"]');
    await expect(chart.getByTestId("vega-chart").locator("svg, canvas").first()).toBeVisible({ timeout: 30_000 });
    await page.screenshot({ path: join(SHOTS, "05-revenue-chart.png"), fullPage: true });
    await chart.getByText("Show the figures").click();
    console.log(`T-05 ${REVENUE}: ${(await chart.getByRole("table").innerText()).replace(/\s+/g, " ")}`);
  });

  test("T-05: the owner approves Example Proposal's level-2 proposal, stored and never carried out", async ({
    page,
  }) => {
    test.setTimeout(10 * 60_000);
    await runFromMyTools(page, PROPOSAL);
    await page.waitForURL(/\/toolkit\/tools\/ref\.action\/runs\/[^/]+$/, { timeout: 60_000 });
    await expect(page.getByText("Succeeded", { exact: true }).first()).toBeVisible({ timeout: 8 * 60_000 });
    const card = page.locator('[data-block="action_proposal"]').first();
    await expect(card).toContainText("Level 2");
    await expect(card).toContainText("Proposals are never carried out on their own.");
    await card.getByRole("button", { name: "Approve" }).click();
    await expect(said(page, /^Approved\. Nothing is carried out on its own\./)).toBeVisible({ timeout: 60_000 });
    await page.reload();
    await expect(card.getByText("approved", { exact: true })).toBeVisible({ timeout: 30_000 });
    await page.screenshot({ path: join(SHOTS, "06-proposal-approved.png"), fullPage: true });
    console.log(`T-05 ${PROPOSAL}: ${(await card.innerText()).replace(/\s+/g, " ")}`);
  });
});

/** T-04: run a tool now, through its parameters form when it has one, with the defaults. */
async function runFromMyTools(page: Page, name: string): Promise<void> {
  await page.goto("/toolkit/mine");
  const tool = page.getByRole("article", { name });
  await expect(tool).toBeVisible();
  const withForm = tool.getByRole("button", { name: "Run now…" });
  if (await withForm.isVisible()) {
    await withForm.click();
    await page.getByRole("form", { name: `Run ${name}` }).getByRole("button", { name: "Run" }).click();
  } else {
    await tool.getByRole("button", { name: "Run now" }).click();
  }
}

/** The notice an action left (the navigation's badges are statuses too). */
function said(page: Page, text: RegExp) {
  return page.getByRole("status").filter({ hasText: text });
}

/** D-07's entities that have records, with their counts. */
async function counts(page: Page): Promise<string> {
  const rows = await page.getByRole("table", { name: "Entities" }).getByRole("row").allInnerTexts();
  return rows
    .slice(1)
    .map((r) => r.split("\t"))
    .filter((c) => c[2] && c[2].trim() !== "0")
    .map((c) => `${c[0].trim()} ${c[2].trim()}`)
    .join(", ");
}
