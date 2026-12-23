/**
 * Phase 4 demo script (SPEC §13 P4, plan §5): Kesari Naturals (D2C, India) lists Shopify, Razorpay, Meta Ads, Zoho
 * Books, and types "Dukaan", which the catalog knows only as a hypothesis with no connector. O-03 plans API for the four
 * and files for the fifth, with the browser recipe (the AI navigator) named for later. Not part of the E2E suite:
 * `pnpm --filter @dcs/e2e demo` against a fresh stack (`make dev`, compose's `vendor-sim` on port 8090) where Phase 3's
 * reference tools are published (its journey or demo first). Screenshots go to docs/phases/assets/P4/; what each page
 * said is printed.
 * - **O-02 → O-03:** the owner picks four systems from the catalog and types the fifth; the plan says how each is
 *   connected.
 * - **Shopify by OAuth:** the shop's address, then the mock provider's sign-in page (Allow). Shopify's cassettes are
 *   recordings whose GraphQL query pins the sync's start time, so the simulator answers its sign-in and check, not a
 *   sync: the data in this demo is Razorpay's.
 * - **Razorpay by key:** connected, tested and synced from the simulator's cassettes (read from 2026-01-01, the day
 *   they were written for).
 * - **O-05** follows the data to core and the toolkit; **T-01** then offers Revenue by Month from the payments.
 * - **Revoked at the vendor:** `POST /_sim/revoke?provider=shopify` ends every Shopify token. The source's token watch
 *   (a probe every five minutes, then a refused refresh) turns it "Sign in again" and notifies the owner.
 */
import { mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test, type Page } from "@playwright/test";

import { acceptDpa, setBooksCurrency, signUpCustomer } from "../specs/helpers";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const SHOTS = join(ROOT, "docs", "phases", "assets", "P4");
const STATE = "test-results/.auth/demo4.json";
const SIMULATOR = process.env.E2E_VENDOR_SIM ?? "http://localhost:8090";
const PICKED = ["Shopify", "Razorpay", "Meta Ads", "Zoho Books"];
const UNKNOWN = "Dukaan";
const SHOP = "kesari-naturals.myshopify.com";
const sources: Record<string, string> = {};

test.use({ viewport: { width: 1440, height: 900 } });
test.describe.configure({ mode: "serial" });

test("Kesari Naturals signs up: a D2C brand in India, books in rupees", async ({ page }) => {
  test.setTimeout(5 * 60_000);
  mkdirSync(SHOTS, { recursive: true });
  await signUpCustomer(page, "Kesari Naturals", "demo4");
  await setBooksCurrency(page, "INR");
  await acceptDpa(page);
  await expect(page).toHaveURL(/\/onboarding\/tools$/);
  await page.context().storageState({ path: STATE });
});

test.describe("with Kesari Naturals signed in", () => {
  test.use({ storageState: STATE });

  test("O-02 → O-03: API for four systems, files and a browser recipe later for Dukaan", async ({ page }) => {
    await page.goto("/onboarding/tools");
    for (const name of PICKED) await addFromCatalog(page, name);
    await page.getByLabel("Not listed? Type its name").fill(UNKNOWN);
    await page.getByRole("button", { name: "Add it" }).click();
    await page.screenshot({ path: join(SHOTS, "01-o02-tools.png"), fullPage: true });
    const started = Date.now();
    await page.getByRole("button", { name: "Make my plan" }).click();
    await expect(page).toHaveURL(/\/onboarding\/plan$/, { timeout: 30_000 });
    await expect(page.getByRole("article")).toHaveCount(PICKED.length + 1);
    console.log(`O-03 in ${Date.now() - started} ms`);
    await page.screenshot({ path: join(SHOTS, "02-o03-plan.png"), fullPage: true });
    for (const item of await page.getByRole("article").all()) console.log(`O-03: ${text(await item.innerText())}`);
  });

  test("Shopify is connected by OAuth at the mock provider", async ({ page }) => {
    test.setTimeout(5 * 60_000);
    await page.goto("/onboarding/plan");
    await page.getByRole("article", { name: "Shopify" }).getByRole("link", { name: "Connect" }).click();
    await expect(page).toHaveURL(/\/sources\/new\/api\/shopify\?plan=/);
    await page.getByLabel("Shop address").fill(SHOP);
    await page.screenshot({ path: join(SHOTS, "03-s03-shopify.png"), fullPage: true });
    await page.getByRole("button", { name: /^Connect and sign in with/ }).click();
    await expect(page.getByRole("link", { name: "Allow" })).toBeVisible({ timeout: 30_000 });
    await page.screenshot({ path: join(SHOTS, "04-mock-provider-sign-in.png"), fullPage: true });
    await page.getByRole("link", { name: "Allow" }).click();
    await expect(page).toHaveURL(/\/sources\/[0-9a-f-]{36}\?signin=ok/, { timeout: 60_000 });
    await expect(page.getByText("Signed in", { exact: true }).first()).toBeVisible();
    sources.shopify = page.url().split("?")[0] as string;
    await page.screenshot({ path: join(SHOTS, "05-s08-shopify-signed-in.png"), fullPage: true });
  });

  test("Razorpay is connected by its key and synced", async ({ page }) => {
    test.setTimeout(10 * 60_000);
    await page.goto("/onboarding/plan");
    await page.getByRole("article", { name: "Razorpay" }).getByRole("link", { name: "Connect" }).click();
    await page.getByLabel("Key ID").fill("rzp_test_cassette");
    await page.getByLabel("Key secret").fill("cassette-secret");
    await page.getByLabel("Read data from").fill("2026-01-01");
    await page.getByRole("button", { name: "Connect and test" }).click();
    await expect(page.getByText("Signed in: DCS can read your data.")).toBeVisible({ timeout: 60_000 });
    await page.getByRole("button", { name: "Sync now" }).click();
    // the page goes on to the run's own (S-09) once the sync is under way
    await expect(page).toHaveURL(/\/sources\/[0-9a-f-]{36}\/runs\/[0-9a-f-]{36}$/, { timeout: 60_000 });
    sources.razorpay = page.url().replace(/\/runs\/[^/]+$/, "");
    const history = page.getByRole("table", { name: "Sync history" });
    await expect(async () => {
      await page.goto(`${sources.razorpay}?tab=history`);
      await expect(history.getByText("Done", { exact: true }).first()).toBeVisible({ timeout: 3_000 });
    }).toPass({ timeout: 6 * 60_000, intervals: [5_000] });
    await page.screenshot({ path: join(SHOTS, "06-s08-razorpay-synced.png"), fullPage: true });
    console.log(`S-08 Razorpay: ${text(await history.innerText())}`);
  });

  test("O-05 follows the data to core and the toolkit", async ({ page }) => {
    test.setTimeout(10 * 60_000);
    // the readiness profile comes with the first load; the toolkit has been assessed since sign-up
    const readiness = page.getByRole("listitem", { name: "Readiness" });
    await expect(async () => {
      await page.goto("/onboarding/status");
      await expect(readiness).toContainText("Done", { timeout: 3_000 });
    }).toPass({ timeout: 8 * 60_000, intervals: [10_000] });
    await page.screenshot({ path: join(SHOTS, "07-o05-status.png"), fullPage: true });
    for (const stage of await page.getByRole("listitem").all()) {
      const name = await stage.getAttribute("aria-label");
      if (name) console.log(`O-05 ${name}: ${text(await stage.innerText())}`);
    }
  });

  test("T-01's toolkit changes: Revenue by Month from Razorpay's payments", async ({ page }) => {
    test.setTimeout(6 * 60_000);
    const revenue = page.getByRole("article", { name: "Revenue by Month" });
    await expect(async () => {
      await page.goto("/toolkit/recommendation");
      await expect(revenue.getByRole("button", { name: /^Activate/ })).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 5 * 60_000, intervals: [5_000] });
    await page.screenshot({ path: join(SHOTS, "08-t01-recommendation.png"), fullPage: true });
    console.log(`T-01 Revenue by Month: ${text(await revenue.innerText())}`);
  });

  test("a token revoked at Shopify turns the source to Sign in again and notifies the owner", async ({ page }) => {
    test.setTimeout(10 * 60_000);
    test.skip(!sources.shopify, "Shopify was not connected");
    const revoked = await page.request.post(`${SIMULATOR}/_sim/revoke?provider=shopify`);
    expect(revoked.ok()).toBe(true);
    console.log(`simulator: ${JSON.stringify(await revoked.json())}`);
    const started = Date.now();
    await expect(async () => {
      await page.goto(sources.shopify as string);
      await expect(page.getByText("Sign in again").first()).toBeVisible({ timeout: 3_000 });
    }).toPass({ timeout: 8 * 60_000, intervals: [15_000] });
    console.log(`S-08 Shopify asks for a new sign-in after ${Math.round((Date.now() - started) / 1000)} s`);
    await page.screenshot({ path: join(SHOTS, "09-s08-shopify-sign-in-again.png"), fullPage: true });
    await page.goto("/notifications");
    const notice = page.getByText(/stopped accepting DCS's sign-in/).first();
    await expect(notice).toBeVisible({ timeout: 30_000 });
    await page.screenshot({ path: join(SHOTS, "10-x01-notification.png"), fullPage: true });
    console.log(`X-01: ${text(await notice.innerText())}`);
  });
});

async function addFromCatalog(page: Page, name: string): Promise<void> {
  await page.getByLabel("Find a tool").fill(name);
  await page.getByRole("button", { name: "Search", exact: true }).click();
  const add = page.getByRole("list", { name: "Found" }).getByRole("button", { name: `Add ${name}`, exact: true });
  await expect(add).toBeVisible({ timeout: 15_000 });
  await add.click();
}

function text(s: string): string {
  return s.replace(/\s+/g, " ").trim();
}
