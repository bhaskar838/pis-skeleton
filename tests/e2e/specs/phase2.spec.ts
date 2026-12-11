/**
 * Phase 2 E2E (SPEC §13 P2, plan P2-T16): "customer xlsx → auto-mapped → one field to review → owner accepts in
 * D-03 → rows in D-07". A new customer signs up, says its books are in rupees (an amount needs a currency) and
 * uploads a workbook of return requests (the corpus's `b_kesari_naturals/returns.csv`, written as a sheet called
 * Returns). The mapping worker maps it without anyone asking (in dev the model echoes the rule draft):
 *  - every field is certain except one: the request date is a day with no time of day, read as a timestamp at
 *    midnight, so that field waits for a person (ADR-0066) and the version stays a draft;
 *  - D-04 lists the version: not confident enough to accept on its own;
 *  - D-03 shows that one field at 80 % and every other at 100 %. The owner accepts the version, which becomes the
 *    live one and is loaded;
 *  - D-07 counts 30 returns. A return opened there shows the reason and the refund the file gives for it, the
 *    source key it came from, and the columns no field holds, kept beside it.
 */
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test, type Page } from "@playwright/test";

import { acceptDpa, chooseFile, setBooksCurrency, signUpCustomer, xlsx } from "./helpers";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const STATE = "test-results/.auth/phase2.json";
const FILE = "returns.xlsx";
const SHEET = "Returns";
// The corpus file's rows: a header and 30 returns. No cell holds a comma or a quote.
const ROWS = readFileSync(join(ROOT, "fixtures/corpus/b_kesari_naturals/returns.csv"), "utf8")
  .trimEnd()
  .split(/\r?\n/)
  .map((line) => line.split(","));
const RETURNS = ROWS.length - 1;
const UNDER_REVIEW = "requested_at"; // the one field below τ_auto

test.describe.configure({ mode: "serial" });

test("a new customer signs up, keeps its books in rupees and accepts the DPA", async ({ page }) => {
  await signUpCustomer(page, "Kesari Naturals Returns", "phase2");
  await setBooksCurrency(page, "INR");
  await acceptDpa(page);
  await page.context().storageState({ path: STATE });
});

test.describe("with the customer signed in", () => {
  test.use({ storageState: STATE });

  test("a workbook of returns is uploaded and read", async ({ page }, testInfo) => {
    test.setTimeout(10 * 60_000);
    const file = testInfo.outputPath(FILE);
    writeFileSync(file, xlsx(SHEET, ROWS));
    await page.goto("/sources/upload");
    await chooseFile(page, file);
    const row = page.getByRole("row").filter({ hasText: FILE }).first();
    await expect(row.getByText("Ready", { exact: true })).toBeVisible({ timeout: 8 * 60_000 });
  });

  test("D-04 lists its mapping, mapped on its own but not confident enough to accept", async ({ page }) => {
    test.setTimeout(10 * 60_000); // the mapping worker loads its embedding model on its first dataset
    await page.goto("/studio/reviews");
    const item = page.getByRole("table", { name: "Review items" }).getByRole("row").filter({ hasText: SHEET });
    await expect(async () => {
      await page.reload();
      await expect(item).toHaveCount(1, { timeout: 2_000 });
    }).toPass({ timeout: 8 * 60_000, intervals: [5_000] });
    await expect(item).toContainText("v1");
    await expect(item).toContainText("return");
    await expect(item).toContainText("Not confident enough to accept on its own");
    await item.getByRole("link", { name: SHEET, exact: true }).click();
    await expect(page).toHaveURL(/\/studio\/mapping\/[0-9a-f-]{36}/);
  });

  test("D-03 shows the one field to review, and the owner accepts the version", async ({ page }) => {
    await openWorkbench(page);
    const versions = page.getByRole("navigation", { name: "Versions" });
    await expect(versions.getByRole("link", { name: /v1/ })).toContainText("Draft");

    const confidences = await fieldConfidences(page);
    expect(confidences.get(UNDER_REVIEW)).toBe(80);
    expect([...confidences].filter(([, c]) => c < 90).map(([f]) => f)).toEqual([UNDER_REVIEW]);
    expect(confidences.get("number")).toBe(100);
    expect(confidences.get("refund_minor")).toBe(100);

    await page.getByRole("button", { name: "Accept version 1" }).click();
    const v1 = versions.getByRole("link", { name: /v1/ });
    await expect(v1).toContainText("Accepted", { timeout: 60_000 });
    await expect(v1).toContainText("Live");
  });

  test("D-07 counts the returns, and a return reads as the file says", async ({ page }) => {
    test.setTimeout(5 * 60_000);
    await page.goto("/studio/model");
    const entity = page.getByRole("table", { name: "Entities" }).getByRole("row").filter({
      has: page.getByRole("link", { name: "Return", exact: true }),
    });
    await expect(async () => {
      await page.reload();
      await expect(entity.getByRole("cell").nth(2)).toHaveText(String(RETURNS), { timeout: 2_000 });
    }).toPass({ timeout: 4 * 60_000, intervals: [5_000] });

    await entity.getByRole("link", { name: "Return", exact: true }).click();
    const records = page.getByRole("table", { name: "Return records" });
    await expect(records.getByRole("row")).not.toHaveCount(0);
    await records.getByRole("row").nth(1).getByRole("link").first().click();
    await expect(page).toHaveURL(/\/studio\/model\/return\/[0-9a-f-]{36}/);
    await expect(page.getByRole("table", { name: "Source records" })).toBeVisible(); // the record's page, not the list's

    const id = (await page.getByRole("heading", { level: 1 }).innerText()).trim();
    const source = ROWS.find((r) => r[0] === id);
    expect(source, `the return ${id} is in the file`).toBeDefined();
    const [, , , reason, , refund] = source as string[];
    await expect(page.getByText(reason, { exact: true }).first()).toBeVisible();
    const rupees = `₹${Number(refund).toLocaleString("en-IN", { minimumFractionDigits: 2 })}`; // in minor units in core
    await expect(page.getByText(rupees, { exact: true })).toBeVisible();
    await expect(page.getByRole("table", { name: "Source records" })).toContainText(id);
    await expect(page.getByText("Other fields from the source")).toBeVisible();
    await expect(page.getByText("Refund Mode").first()).toBeVisible(); // a column no field holds, kept
  });
});

/** The Workbench of the uploaded sheet, from the mapping list (D-03). */
async function openWorkbench(page: Page): Promise<void> {
  await page.goto("/studio/mapping");
  await page.getByRole("link", { name: SHEET, exact: true }).first().click();
  await expect(page).toHaveURL(/\/studio\/mapping\/[0-9a-f-]{36}/);
  await expect(page.getByLabel("Column to field links").locator(".react-flow__node").first()).toBeVisible();
}

/** Each field node on the link canvas, by its label, with its confidence in per cent (fields set by hand left out). */
async function fieldConfidences(page: Page): Promise<Map<string, number>> {
  const nodes = page.getByLabel("Column to field links").locator('.react-flow__node[data-id^="f:"]');
  await expect(nodes.first()).toBeVisible();
  const found = new Map<string, number>();
  for (const node of await nodes.all()) {
    const [label, chip] = await node.locator("span").allInnerTexts();
    const percent = chip?.match(/^(\d+) %$/);
    if (label && percent) found.set(label.trim(), Number(percent[1]));
  }
  return found;
}
