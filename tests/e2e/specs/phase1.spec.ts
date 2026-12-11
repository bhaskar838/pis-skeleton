/**
 * Phase 1 E2E (SPEC §13 P1 tests): "upload a ZIP with xlsx + csv + pdf → all datasets appear in D-01 with correct
 * locators in D-02". A new customer signs up and accepts the DPA, chooses one ZIP in the upload centre, and then:
 *  - D-01 lists every table found in it (four from the workbook, one from the CSV, two tables and the text of the PDF),
 *    each with its row count and the parser that read it;
 *  - D-02 says where each table sits (the member, inside the ZIP) and where a chosen row came from (cells, line, page).
 * The PDF is read by the document workers: start the stack with `docker compose --profile heavy up -d`.
 */
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test, type Page } from "@playwright/test";

import { acceptDpa, chooseFile, signUpCustomer, zip } from "./helpers";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const STATE = "test-results/.auth/phase1.json";
const ZIP_NAME = "northwind_bundle.zip";
// The ZIP's members, from the Messy Data Corpus and the document parser's corpus.
const MEMBERS: [string, string][] = [
  ["members.xlsx", "fixtures/corpus/a_northwind_fitness/members.xlsx"],
  ["trainers.csv", "fixtures/corpus/a_northwind_fitness/trainers.csv"],
  ["reports/quarterly_report.pdf", "services/parse_docs/tests/corpus/report.pdf"],
];
// Every table in it: name, rows, read as.
const DATASETS: [string, string, string][] = [
  ["Koramangala", "32", "Spreadsheet"],
  ["Indiranagar", "32", "Spreadsheet"],
  ["HSR Layout", "32", "Spreadsheet"],
  ["cells outside tables", "3", "Spreadsheet"],
  ["data", "12", "CSV / text"],
  ["page 1 table 1", "3", "Document"],
  ["page 1 table 2", "2", "Document"],
  ["text", "9", "Document"],
];

test.describe.configure({ mode: "serial" });

test("a new customer signs up and accepts the DPA", async ({ page }) => {
  await signUpCustomer(page, "Northwind Fitness Files", "phase1");
  await acceptDpa(page);
  await page.context().storageState({ path: STATE });
});

test.describe("with the customer signed in", () => {
  test.use({ storageState: STATE });

  test("a ZIP with a workbook, a CSV and a PDF is read to the end", async ({ page }, testInfo) => {
    test.setTimeout(15 * 60_000); // the first PDF loads the layout and table models
    const file = testInfo.outputPath(ZIP_NAME);
    writeFileSync(file, zip(MEMBERS.map(([name, path]) => ({ name, data: readFileSync(join(ROOT, path)) }))));

    await page.goto("/sources/upload");
    await chooseFile(page, file);
    const row = page.getByRole("row").filter({ hasText: ZIP_NAME }).first();
    await expect(row.getByText("Ready", { exact: true })).toBeVisible({ timeout: 12 * 60_000 });
  });

  test("D-01 lists every table in the ZIP", async ({ page }) => {
    await page.goto("/studio/datasets");
    const table = page.getByRole("table", { name: "Datasets" });
    await expect(table.getByRole("row")).toHaveCount(DATASETS.length + 1); // and the header
    for (const [name, rows, readAs] of DATASETS) {
      const row = datasetRow(page, name);
      await expect(row).toHaveCount(1);
      await expect(row.getByRole("cell").nth(1)).toHaveText(rows);
      await expect(row.getByRole("cell").nth(3)).toHaveText(readAs);
    }
  });

  test("D-02 says where each table and row came from", async ({ page }) => {
    // [dataset, where the table sits, value of its first row's first cell, where that row is in its file]
    const cases: [string, string[], string, string][] = [
      ["Koramangala", ["members.xlsx in northwind_bundle.zip", "Sheet Koramangala", "cells A1:H34"], "Reyansh Dyal", "Sheet Koramangala, cells A3:H3"],
      ["data", ["trainers.csv in northwind_bundle.zip", "delimiter ;"], "Isaiah Suresh", "Line 2"],
      ["page 1 table 1", ["reports/quarterly_report.pdf in northwind_bundle.zip", "page 1", "table 1"], "North", "Page 1, table 1, row 2"],
      ["text", ["reports/quarterly_report.pdf in northwind_bundle.zip", "the text of the document"], "1", "Page 1, block 1"],
    ];
    for (const [name, table, value, row] of cases) {
      await page.goto("/studio/datasets");
      await datasetRow(page, name).getByRole("link", { name, exact: true }).click();
      await expect(page.getByRole("heading", { level: 1, name, exact: true })).toBeVisible();
      const facts = page.locator("h1 + p"); // the page header's line under the name
      for (const part of table) await expect(facts).toContainText(part);

      const rows = page.getByRole("table", { name: "Dataset rows" });
      await rows.getByRole("row").nth(1).getByRole("cell").first().getByRole("button").click();
      await expect(page.getByRole("region", { name: "Selected cell" })).toBeVisible();
      await expect(definition(page, "Row")).toHaveText("1");
      await expect(definition(page, "Value")).toHaveText(value);
      await expect(definition(page, "In the file")).toHaveText(row);
    }
  });
});

/** The datasets list's row for the table named `name`. */
function datasetRow(page: Page, name: string) {
  return page
    .getByRole("table", { name: "Datasets" })
    .getByRole("row")
    .filter({ has: page.getByRole("link", { name, exact: true }) });
}

/** What the selected-cell panel says for `term`. */
function definition(page: Page, term: string) {
  return page
    .getByRole("region", { name: "Selected cell" })
    .locator("dt", { hasText: new RegExp(`^${term}$`) })
    .locator("xpath=following-sibling::dd[1]");
}
