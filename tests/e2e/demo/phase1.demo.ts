/**
 * Phase 1 demo script (SPEC §13 P1): "upload northwind_members.xlsx (merged headers, two tables in one sheet),
 * tally_daybook.xml, old_billing.mdb, scan_invoice.jpg → show datasets, profiles, and locators".
 * Not part of the E2E suite: `pnpm --filter @dcs/e2e demo` against a stack with the document workers
 * (`make dev-heavy`). Screenshots go to docs/phases/assets/P1/; what each page said is printed.
 * No corpus workbook has both merged headers and two tables on one sheet, so the members workbook (two-row merged
 * headers on three branch sheets) comes with two_tables_one_sheet.xlsx.
 */
import { copyFileSync, mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test, type Page } from "@playwright/test";

import { acceptDpa, chooseFile, signUpCustomer } from "../specs/helpers";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const SHOTS = join(ROOT, "docs", "phases", "assets", "P1");
// Name in the demo ← file in the corpus.
const FILES: [string, string][] = [
  ["northwind_members.xlsx", "fixtures/corpus/a_northwind_fitness/members.xlsx"],
  ["two_tables_one_sheet.xlsx", "fixtures/corpus/e_chaos_co/two_tables_one_sheet.xlsx"],
  ["tally_daybook.xml", "fixtures/corpus/c_arjun_traders/tally_daybook_fy2024-25.xml"],
  ["old_billing.mdb", "fixtures/corpus/c_arjun_traders/billing_2016.mdb"],
  ["scan_invoice.jpg", "fixtures/corpus/c_arjun_traders/invoice_scan_001.jpg"],
];
// The datasets shown in D-02, with their screenshot's name.
const SHOWN: [string, string][] = [
  ["Koramangala", "03-merged-headers"],
  ["Summary (2)", "04-second-table-on-a-sheet"],
  ["vouchers / ledger entries", "05-tally-child-table"],
  ["Bills", "06-access-table"],
  ["fields", "07-invoice-fields"],
];

test.use({ viewport: { width: 1440, height: 900 } });

test("Phase 1 demo: datasets, profiles and locators", async ({ page }, testInfo) => {
  test.setTimeout(25 * 60_000);
  mkdirSync(SHOTS, { recursive: true });
  await signUpCustomer(page, "Arjun Traders Demo", "demo");
  await acceptDpa(page);

  const paths = FILES.map(([name, source]) => {
    const path = testInfo.outputPath(name);
    copyFileSync(join(ROOT, source), path);
    return path;
  });
  await page.goto("/sources/upload");
  await chooseFile(page, paths);
  for (const [name] of FILES) {
    const row = page.getByRole("row").filter({ hasText: name }).first();
    await expect(row.getByText("Ready", { exact: true })).toBeVisible({ timeout: 15 * 60_000 });
  }
  await page.screenshot({ path: join(SHOTS, "01-upload-centre.png"), fullPage: true });

  await page.goto("/studio/datasets");
  const table = page.getByRole("table", { name: "Datasets" });
  await expect(table.getByText("Profile pending")).toHaveCount(0, { timeout: 5 * 60_000 }); // the list updates live
  await page.screenshot({ path: join(SHOTS, "02-datasets.png"), fullPage: true });
  const listed = await table.getByRole("row").allInnerTexts();
  console.log(`D-01: ${listed.length - 1} datasets\n${listed.slice(1).map((r) => `  ${r.replace(/\s+/g, " ")}`).join("\n")}`);

  for (const [name, shot] of SHOWN) {
    await page.goto("/studio/datasets");
    await table.getByRole("link", { name, exact: true }).click();
    await expect(page.getByRole("heading", { level: 1, name, exact: true })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Profile" })).toBeVisible();
    await page.getByRole("table", { name: "Dataset rows" }).getByRole("row").nth(1).getByRole("cell").first().getByRole("button").click();
    const where = await definition(page, "In the file").innerText();
    console.log(`D-02 ${name}: ${await page.locator("h1 + p").innerText()}\n  row 1 in the file: ${where}`);
    await page.screenshot({ path: join(SHOTS, `${shot}.png`), fullPage: true });
  }
});

function definition(page: Page, term: string) {
  return page
    .getByRole("region", { name: "Selected cell" })
    .locator("dt", { hasText: new RegExp(`^${term}$`) })
    .locator("xpath=following-sibling::dd[1]");
}
