/**
 * Phase 2 demo script (SPEC §13 P2): "continue Northwind Fitness: members.xlsx → Party + Person + Membership; Tally
 * day book → Invoice + Payment via template; show review of the ambiguous "Amt" column; show the core rows and the
 * DRP". Not part of the E2E suite: `pnpm --filter @dcs/e2e demo` against a stack (`make dev`; in dev the mapping
 * model echoes the rule draft). Screenshots go to docs/phases/assets/P2/; what each page said is printed.
 * - **members.xlsx:** three branch sheets of one shape. Each maps to person, with a membership per row, and waits for
 *   a person, because the dev model adds no confidence to the rules'. The owner accepts each.
 * - **The Tally day book** goes through the template: its vouchers become journal entries, accepted on their own,
 *   and its ledger entries wait for a person (a line is keyed by a hash of its values). Invoices and payments from
 *   sales and receipt vouchers are question P2-Q9, so the demo shows journal entries.
 * - **"Amt":** no Northwind file has such a column, so the demo brings `northwind_payments.xlsx`, written here.
 *   The rules leave "Amt" unlinked. In D-03 the owner gives it the payment's amount, dry-runs, saves and accepts.
 */
import { copyFileSync, mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test, type Page } from "@playwright/test";

import { acceptDpa, chooseFile, setBooksCurrency, signUpCustomer, xlsx } from "../specs/helpers";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const SHOTS = join(ROOT, "docs", "phases", "assets", "P2");
// Name in the demo ← file in the corpus.
const FILES: [string, string][] = [
  ["northwind_members.xlsx", "fixtures/corpus/a_northwind_fitness/members.xlsx"],
  ["tally_daybook.xml", "fixtures/corpus/c_arjun_traders/tally_daybook_fy2024-25.xml"],
];
const PAYMENTS = "northwind_payments.xlsx";
const BRANCHES = ["Koramangala", "Indiranagar", "HSR Layout"];
const AMOUNT = 'to_minor(parse_amount(col("Amt"), "en_IN"), "INR")';

test.use({ viewport: { width: 1440, height: 900 } });

test("Phase 2 demo: members, the Tally day book, the Amt column, core rows and the DRP", async ({ page }, testInfo) => {
  test.setTimeout(40 * 60_000);
  mkdirSync(SHOTS, { recursive: true });
  await signUpCustomer(page, "Northwind Fitness Demo", "demo2");
  await setBooksCurrency(page, "INR");
  await acceptDpa(page);

  const paths = FILES.map(([name, source]) => {
    const path = testInfo.outputPath(name);
    copyFileSync(join(ROOT, source), path);
    return path;
  });
  const payments = testInfo.outputPath(PAYMENTS);
  writeFileSync(payments, xlsx("Payments", paymentRows()));
  await page.goto("/sources/upload");
  await chooseFile(page, [...paths, payments]);
  for (const name of [...FILES.map(([n]) => n), PAYMENTS]) {
    const row = page.getByRole("row").filter({ hasText: name }).first();
    await expect(row.getByText("Ready", { exact: true })).toBeVisible({ timeout: 15 * 60_000 });
  }

  // D-04: what the mapping worker left for a person, once every dataset has its first version.
  await page.goto("/studio/reviews");
  const items = page.getByRole("table", { name: "Review items" }).getByRole("row");
  await expect(async () => {
    await page.reload();
    for (const name of [...BRANCHES, "Payments"]) await expect(items.filter({ hasText: name })).toHaveCount(1, { timeout: 2_000 });
  }).toPass({ timeout: 10 * 60_000, intervals: [10_000] });
  await page.screenshot({ path: join(SHOTS, "01-review-queue.png"), fullPage: true });
  const listed = await items.allInnerTexts();
  console.log(`D-04: ${listed.length - 1} items\n${listed.slice(1).map((r) => `  ${r.replace(/\s+/g, " ")}`).join("\n")}`);

  // members.xlsx: person and membership, accepted by the owner, one sheet after another.
  for (const [i, branch] of BRANCHES.entries()) {
    await openWorkbench(page, branch);
    if (i === 0) {
      await page.screenshot({ path: join(SHOTS, "02-members-workbench.png"), fullPage: true });
      console.log(`D-03 ${branch}: ${await linkSummary(page)}`);
    }
    await accept(page, 1);
  }

  // The Tally day book: the template's vouchers, accepted on their own, and its ledger entries, accepted by the owner.
  await openWorkbench(page, "vouchers");
  await expect(page.getByRole("navigation", { name: "Versions" })).toContainText("Accepted automatically");
  await page.screenshot({ path: join(SHOTS, "03-tally-vouchers-template.png"), fullPage: true });
  console.log(`D-03 vouchers: ${await page.getByText(/^Version 1, proposed by/).innerText()}; ${await linkSummary(page)}`);
  await openWorkbench(page, "vouchers / ledger entries");
  await accept(page, 1);

  // "Amt": the rules leave it unlinked; the owner gives it the payment's amount.
  await openWorkbench(page, "Payments");
  await page.screenshot({ path: join(SHOTS, "04-amt-unlinked.png"), fullPage: true });
  console.log(`D-03 Payments before: ${await linkSummary(page)}`);
  await page.locator("#add-field").selectOption("amount_minor");
  await expect(page.getByRole("region", { name: "Expression" }).getByRole("heading", { name: "amount_minor" })).toBeVisible();
  await page.getByLabel("Expression for amount_minor").click();
  await page.keyboard.insertText(AMOUNT);
  const started = Date.now(); // the whole path: the page, control-api, the dry-run queue and back
  await page.getByRole("button", { name: "Dry run" }).click();
  const outcome = page.getByText(/^Your mapping over the first/);
  await expect(outcome).toBeVisible({ timeout: 60_000 });
  console.log(`D-03 dry run: ${((Date.now() - started) / 1000).toFixed(1)} s from the click. ${await outcome.innerText()}`);
  await expect(page.getByRole("button", { name: "Dry run" })).toBeEnabled({ timeout: 60_000 });
  await page.screenshot({ path: join(SHOTS, "05-amt-linked-dry-run.png"), fullPage: true });
  await page.getByRole("button", { name: "Save as a new version" }).click();
  await expect(page.getByRole("navigation", { name: "Versions" }).getByRole("link", { name: /v2/ })).toBeVisible({ timeout: 60_000 });
  await page.goto(page.url().replace(/\?.*$/, "") + "?version=2");
  await accept(page, 2);
  console.log(`D-03 Payments after: ${await linkSummary(page)}`);

  // D-07: the core rows; D-09: the Data Readiness Profile.
  await page.goto("/studio/model");
  const entities = page.getByRole("table", { name: "Entities" });
  await expect(async () => {
    await page.reload();
    for (const label of ["Person", "Membership", "Journal entry", "Payment"]) {
      const row = entities.getByRole("row").filter({ has: page.getByRole("link", { name: label, exact: true }) });
      await expect(row.getByRole("cell").nth(2)).not.toHaveText("0", { timeout: 2_000 });
    }
  }).toPass({ timeout: 10 * 60_000, intervals: [10_000] });
  await page.screenshot({ path: join(SHOTS, "06-core-entities.png"), fullPage: true });
  const counts = (await entities.getByRole("row").allInnerTexts())
    .slice(1)
    .map((r) => r.split("\t"))
    .filter((c) => c[2] && c[2].trim() !== "0")
    .map((c) => `  ${c[0].trim()}: ${c[2].trim()}`);
  console.log(`D-07: entities with records\n${counts.join("\n")}`);
  await entities.getByRole("link", { name: "Person", exact: true }).click();
  await page.getByRole("table", { name: "Person records" }).getByRole("row").nth(1).getByRole("link").first().click();
  await expect(page.getByRole("table", { name: "Source records" })).toBeVisible();
  await page.screenshot({ path: join(SHOTS, "07-person-record.png"), fullPage: true });

  await page.goto("/studio/readiness");
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  await page.screenshot({ path: join(SHOTS, "08-readiness.png"), fullPage: true });
  console.log(`D-09: ${(await page.locator("main").innerText()).split("\n").slice(0, 12).join(" | ")}`);
});

/** Sixty receipts of the members' fees: a receipt number, the member, the day, the amount as "Amt", the mode. */
function paymentRows(): string[][] {
  const modes = ["UPI", "Cash", "Card"];
  const fees = ["1500.00", "2500.00", "4000.00"];
  const rows = [["Receipt No", "Member", "Date", "Amt", "Mode"]];
  for (let i = 0; i < 60; i++) {
    const day = String((i % 28) + 1).padStart(2, "0");
    rows.push([`NWF-R-${1001 + i}`, `NWF-${String(1 + (i % 32)).padStart(4, "0")}`, `${day}/11/2025`, fees[i % 3], modes[i % 3]]);
  }
  return rows;
}

/** The Workbench of a dataset, from the mapping list (D-03). */
async function openWorkbench(page: Page, name: string): Promise<void> {
  await page.goto("/studio/mapping");
  await page.getByRole("table", { name: "Mapped datasets" }).getByRole("link", { name, exact: true }).first().click();
  await expect(page.getByLabel("Column to field links").locator(".react-flow__node").first()).toBeVisible();
}

/** Accept the version shown, and wait until it is the live one. */
async function accept(page: Page, version: number): Promise<void> {
  await page.getByRole("button", { name: `Accept version ${version}` }).click();
  const link = page.getByRole("navigation", { name: "Versions" }).getByRole("link", { name: new RegExp(`v${version}`) });
  await expect(link).toContainText("Live", { timeout: 60_000 });
}

/** The canvas's field nodes in words: "field 100 %, …". */
async function linkSummary(page: Page): Promise<string> {
  const nodes = page.getByLabel("Column to field links").locator('.react-flow__node[data-id^="f:"]');
  const texts = await nodes.allInnerTexts();
  return texts.map((t) => t.replace(/\s+/g, " ").trim()).join(", ");
}
