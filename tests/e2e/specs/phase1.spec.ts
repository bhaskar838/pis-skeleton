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
import { crc32, deflateRawSync } from "node:zlib";

import { expect, test, type Page } from "@playwright/test";

import { acceptDpa, chooseFile, signUpCustomer } from "./helpers";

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

/** A ZIP of the given members, deflated, with UTF-8 names (APPNOTE 6.3: local headers, central directory, end). */
function zip(entries: { name: string; data: Buffer }[]): Buffer {
  const DOS_DATE = ((2025 - 1980) << 9) | (1 << 5) | 1; // 2025-01-01, 00:00
  const parts: Buffer[] = [];
  const central: Buffer[] = [];
  let offset = 0;
  for (const { name, data } of entries) {
    const packed = deflateRawSync(data);
    const path = Buffer.from(name, "utf8");
    const crc = crc32(data);
    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(20, 4); // version needed: 2.0
    local.writeUInt16LE(0x0800, 6); // the name is UTF-8
    local.writeUInt16LE(8, 8); // deflate
    local.writeUInt16LE(0, 10);
    local.writeUInt16LE(DOS_DATE, 12);
    local.writeUInt32LE(crc, 14);
    local.writeUInt32LE(packed.length, 18);
    local.writeUInt32LE(data.length, 22);
    local.writeUInt16LE(path.length, 26);
    local.writeUInt16LE(0, 28);
    const entry = Buffer.alloc(46);
    entry.writeUInt32LE(0x02014b50, 0);
    entry.writeUInt16LE(20, 4); // made by: 2.0, MS-DOS
    entry.writeUInt16LE(20, 6);
    entry.writeUInt16LE(0x0800, 8);
    entry.writeUInt16LE(8, 10);
    entry.writeUInt16LE(0, 12);
    entry.writeUInt16LE(DOS_DATE, 14);
    entry.writeUInt32LE(crc, 16);
    entry.writeUInt32LE(packed.length, 20);
    entry.writeUInt32LE(data.length, 24);
    entry.writeUInt16LE(path.length, 28);
    entry.writeUInt32LE(offset, 42); // the rest (extra, comment, disk, attributes) stays 0
    parts.push(local, path, packed);
    central.push(entry, path);
    offset += local.length + path.length + packed.length;
  }
  const directory = Buffer.concat(central);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0);
  end.writeUInt16LE(entries.length, 8);
  end.writeUInt16LE(entries.length, 10);
  end.writeUInt32LE(directory.length, 12);
  end.writeUInt32LE(offset, 16);
  return Buffer.concat([...parts, directory, end]);
}
