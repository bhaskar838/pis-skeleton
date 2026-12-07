/**
 * P1-T15: performance and resilience of the file path on the dev stack, through the customer's own pages (SPEC §13
 * P1: "A 1M-row CSV is ingested and previewable in under 3 minutes on the dev stack"; "upload 2 GB CSV resumable
 * (kill connection mid-way → resume)"):
 *  1. a new customer signs up, enrols MFA and accepts the DPA (no file is taken without it);
 *  2. a 1M-row CSV, chosen in the upload centre, shows its rows in the dataset page in under 3 minutes;
 *  3. the same file again is "Already received" and read no second time;
 *  4. a 2 GiB CSV: partway, the network drops (the browser goes offline and its open connection to the upload server
 *     is cut: DevTools' offline mode alone stops only new requests, and the one long PATCH carried on), the upload
 *     centre says "Interrupted", Resume continues from the offset the server confirmed, the server's SHA-256 is the
 *     local file's, and the file is read to the end.
 * Run beside the stack (`make test-perf` on the build server): 2 GiB never crosses a slow link, and cutting the
 * connection needs `ss -K` through passwordless sudo. Timings are written to tests/perf/results/.
 */
import { execFileSync } from "node:child_process";
import { mkdirSync, statSync, writeFileSync } from "node:fs";
import { basename, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test, type Page } from "@playwright/test";

import { enrolTotp, registerOnKeycloak, uniqueEmail, verifyEmail } from "../../e2e/specs/helpers";
import { ordersCsv, sha256, ticketsCsv } from "./data";

const HERE = dirname(fileURLToPath(import.meta.url));
const STATE = join(HERE, "..", "test-results", ".auth", "customer.json");
const RESULTS = join(HERE, "..", "results");
const ROWS = 1_000_000;
const MILLION = /1,000,000|10,00,000/;
const PREVIEW_WITHIN_MS = 180_000; // SPEC §13 P1 exit criterion
const BIG = 2 * 1024 ** 3;
const timings: Record<string, number | string> = { started_at: new Date().toISOString() };

test.describe.configure({ mode: "serial" });

test("a new customer signs up, enrols MFA and accepts the DPA", async ({ page }) => {
  const email = uniqueEmail("perf");
  await page.goto("/auth/sign-up");
  await page.getByLabel("Company name").fill("Perf Traders");
  await page.getByLabel("Country").selectOption("IN");
  await page.getByRole("button", { name: "Continue" }).click();
  await page.waitForURL(/keycloak\.localhost/);
  await registerOnKeycloak(page, email);
  await verifyEmail(page, email);
  await page.waitForURL(/\/auth\/mfa|keycloak\.localhost|:3000\/$/);
  if (page.url().includes("/auth/mfa")) await page.getByRole("button", { name: /two-factor/i }).click();
  await page.waitForURL(/keycloak\.localhost/);
  await enrolTotp(page);
  await page.waitForURL(/:3000\/$/);
  await expect(page.getByText("active", { exact: true })).toBeVisible({ timeout: 60_000 }); // provisioned

  await page.goto("/onboarding/consent");
  await page.getByRole("checkbox", { name: /I accept the data processing agreement/ }).check();
  await page.getByRole("button", { name: /Accept and continue|Save/ }).click();
  await expect(page).not.toHaveURL(/\/onboarding\/consent$/, { timeout: 30_000 });
  await page.context().storageState({ path: STATE });
});

test.describe("with the customer signed in", () => {
  test.use({ storageState: STATE });

  test("a 1M-row CSV is ingested and previewable in under 3 minutes", async ({ page }) => {
    const file = await ordersCsv(ROWS);
    await page.goto("/sources/upload");
    const started = Date.now();
    await choose(page, file);
    const row = uploadRow(page, file);
    await expect(row.getByText("Ready", { exact: true })).toBeVisible({ timeout: PREVIEW_WITHIN_MS });
    const ingested = Date.now();

    await page.goto("/studio/datasets");
    await datasetsOfAMillionRows(page).getByRole("link").first().click(); // a CSV's one table is named "data"
    await expect(page.getByRole("table", { name: "Dataset rows" }).getByText(/^SKU-\d{5}$/).first()).toBeVisible();
    const previewable = Date.now();
    await expect(page.getByText(new RegExp(`(?:${MILLION.source}) rows`))).toBeVisible();

    Object.assign(timings, {
      rows: ROWS,
      csv_bytes: statSync(file).size,
      chosen_to_ready_s: seconds(ingested - started),
      chosen_to_preview_s: seconds(previewable - started),
    });
    expect(previewable - started).toBeLessThan(PREVIEW_WITHIN_MS);
  });

  test("the same file again is recognised and not read a second time", async ({ page }) => {
    const file = await ordersCsv(ROWS);
    await page.goto("/sources/upload");
    const started = Date.now();
    await choose(page, file);
    await expect(page.getByRole("row").filter({ hasText: basename(file) })).toHaveCount(2);
    await expect(uploadRow(page, file).getByText("Already received", { exact: true })).toBeVisible({ timeout: 120_000 });
    timings.duplicate_chosen_to_recognised_s = seconds(Date.now() - started);

    await page.goto("/studio/datasets");
    await expect(datasetsOfAMillionRows(page)).toHaveCount(1);
  });

  test("a 2 GiB upload cut off partway resumes where it stopped and is read to the end", async ({ page, context }) => {
    test.setTimeout(75 * 60_000);
    const file = await ticketsCsv(BIG);
    const size = statSync(file).size;
    const digest = await sha256(file);
    const offsets: Promise<string | null>[] = []; // Upload-Offset of every PATCH (each one carries the rest of the file)
    let port = "";
    page.on("request", (request) => {
      if (request.method() !== "PATCH" || !request.url().includes("/v1/tus/")) return;
      const url = new URL(request.url());
      port = url.port || (url.protocol === "https:" ? "443" : "80");
      offsets.push(request.headerValue("upload-offset"));
    });

    await page.goto("/sources/upload");
    const started = Date.now();
    await choose(page, file);
    const row = uploadRow(page, file);
    const progress = row.getByRole("progressbar", { name: "Upload progress" });
    await expect.poll(async () => Number(await progress.getAttribute("value")), { timeout: 15 * 60_000 }).toBeGreaterThanOrEqual(30);

    await context.setOffline(true); // the network drops: the client sees it is offline and does not retry...
    cutConnections(port); // ...and the transfer under way breaks
    await expect(row.getByText(/^Interrupted/)).toBeVisible({ timeout: 120_000 });
    await context.setOffline(false);
    const before = offsets.length;
    await row.getByRole("button", { name: "Resume" }).click();
    await expect.poll(() => offsets.length, { timeout: 60_000 }).toBeGreaterThan(before);
    const resumedAt = Number(await offsets[before]);
    expect(resumedAt).toBeGreaterThanOrEqual(0.25 * size); // continued, not started again
    expect(resumedAt).toBeLessThan(size);

    await expect(row.getByText(/^(Received|Processing|Ready)$/)).toBeVisible({ timeout: 20 * 60_000 });
    const sent = Date.now();
    await expect(row.getByText("Ready", { exact: true })).toBeVisible({ timeout: 50 * 60_000 });
    const ingested = Date.now();

    await row.getByRole("link", { name: "Details" }).click();
    await expect(page.getByTestId("sha256")).toHaveText(digest); // the server has the same bytes
    Object.assign(timings, {
      big_bytes: size,
      big_resumed_at_offset: resumedAt,
      big_chosen_to_sent_s: seconds(sent - started),
      big_sent_to_ready_s: seconds(ingested - sent),
    });
  });
});

test.afterAll(() => {
  mkdirSync(RESULTS, { recursive: true });
  const name = `${String(timings.started_at).replace(/[:.]/g, "-")}.json`;
  writeFileSync(join(RESULTS, name), `${JSON.stringify(timings, null, 2)}\n`);
});

/** Cut this machine's open TCP connections to the upload port, as a dropped network does. */
function cutConnections(port: string): void {
  expect(port, "the upload server's port, from the PATCH seen").toMatch(/^\d+$/);
  execFileSync("sudo", ["-n", "ss", "-K", "-t", "state", "established", `( dport = :${port} )`], { stdio: "ignore" });
}

/** Choose a file in the upload centre once React has hydrated its input (a change before that is lost). */
async function choose(page: Page, file: string): Promise<void> {
  const input = page.getByLabel("Choose files to upload");
  await input.evaluate((el) => new Promise<void>((done) => {
    const ready = () => Object.keys(el).some((key) => key.startsWith("__reactProps"));
    const wait = () => (ready() ? done() : setTimeout(wait, 50));
    wait();
  }));
  await input.setInputFiles(file);
}

/** The rows of the datasets list for a table of 1,000,000 rows (grouped as in English or in India). */
function datasetsOfAMillionRows(page: Page) {
  return page.getByRole("table", { name: "Datasets" }).getByRole("row").filter({ hasText: MILLION });
}

/** The newest row of the upload centre for this file. */
function uploadRow(page: Page, file: string) {
  return page.getByRole("row").filter({ hasText: basename(file) }).first();
}

function seconds(ms: number): number {
  return Math.round(ms / 100) / 10;
}
