/**
 * Phase 4's journey (P4-T14, plan §4): a new customer lists HubSpot, Razorpay and a tool the catalog does not know on
 * O-02; O-03 plans API for the first two and files for the third, with a browser recipe named for later; HubSpot is
 * connected by OAuth through the vendor simulator (compose's `vendor-sim`, its sign-in page's Allow) and Razorpay by its
 * key, each synced from the simulator's cassettes; O-03 ticks both, O-05 follows the data to core and the toolkit, and
 * T-01 offers Revenue by Month from Razorpay's payments.
 *
 * The reference tools are imported and published by Phase 3's journey, which runs before this one on the same stack.
 * The Razorpay source reads from 2026-01-01, the day its cassettes were written for.
 */
import { expect, test, type Page } from "@playwright/test";

import { acceptDpa, setBooksCurrency, signUpCustomer } from "./helpers";

const STATE = "test-results/.auth/phase4.json";
const UNKNOWN = "Dukaan Billing";

test.describe.configure({ mode: "serial" });

async function addFromCatalog(page: Page, name: string): Promise<void> {
  await page.getByLabel("Find a tool").fill(name);
  await page.getByRole("button", { name: "Search", exact: true }).click();
  const add = page.getByRole("list", { name: "Found" }).getByRole("button", { name: `Add ${name}`, exact: true });
  await expect(add).toBeVisible({ timeout: 15_000 });
  await add.click();
}

/** Sync now: the page goes on to the run's own (S-09) once the sync is under way; the source's address, from the run's. */
async function syncNow(page: Page): Promise<string> {
  await page.getByRole("button", { name: "Sync now" }).click();
  await expect(page).toHaveURL(/\/sources\/[0-9a-f-]{36}\/runs\/[0-9a-f-]{36}$/, { timeout: 60_000 });
  return page.url().replace(/\/runs\/[^/]+$/, "");
}

/** The source's sync history shows a finished sync ("Done"), read again until it does. */
async function synced(page: Page, sourceUrl: string): Promise<void> {
  await expect(async () => {
    await page.goto(`${sourceUrl}?tab=history`);
    await expect(page.getByRole("table", { name: "Sync history" }).getByText("Done", { exact: true }).first()).toBeVisible({
      timeout: 3_000,
    });
  }).toPass({ timeout: 6 * 60_000, intervals: [5_000] });
}

test("a new customer signs up, keeps its books in rupees, accepts the DPA and is asked what it uses", async ({ page }) => {
  await signUpCustomer(page, "Kesari Naturals Phase 4", "phase4");
  await setBooksCurrency(page, "INR");
  await acceptDpa(page);
  await expect(page).toHaveURL(/\/onboarding\/tools$/);
  await expect(page.getByRole("heading", { name: "What do you use?" })).toBeVisible();
  await page.context().storageState({ path: STATE });
});

test.describe("with the customer signed in", () => {
  test.use({ storageState: STATE });

  test("O-02 → O-03: API for HubSpot and Razorpay, files for a tool the catalog does not know", async ({ page }) => {
    await page.goto("/onboarding/tools");
    await addFromCatalog(page, "HubSpot");
    await addFromCatalog(page, "Razorpay");
    await page.getByLabel("Not listed? Type its name").fill(UNKNOWN);
    await page.getByRole("button", { name: "Add it" }).click();
    await page.getByRole("button", { name: "Make my plan" }).click();
    await expect(page).toHaveURL(/\/onboarding\/plan$/, { timeout: 30_000 });

    for (const name of ["HubSpot", "Razorpay"]) {
      const item = page.getByRole("article", { name });
      await expect(item).toContainText("Connect the app");
      await expect(item.getByRole("link", { name: "Connect" })).toBeVisible();
    }
    const unknown = page.getByRole("article", { name: UNKNOWN });
    await expect(unknown).toContainText("Upload exports");
    await expect(unknown).toContainText("Browser recipe"); // the AI navigator, named for later
    await expect(page.getByText("0 of 3 tools done")).toBeVisible();
  });

  test("HubSpot is connected by OAuth at the vendor simulator and synced", async ({ page }) => {
    test.setTimeout(10 * 60_000);
    await page.goto("/onboarding/plan");
    await page.getByRole("article", { name: "HubSpot" }).getByRole("link", { name: "Connect" }).click();
    await expect(page).toHaveURL(/\/sources\/new\/api\/hubspot\?plan=/);
    await page.getByRole("button", { name: /^Connect and sign in with/ }).click();
    await page.getByRole("link", { name: "Allow" }).click(); // the simulator's sign-in page
    await expect(page).toHaveURL(/\/sources\/[0-9a-f-]{36}\?signin=ok/, { timeout: 60_000 });
    await expect(page.getByText("Signed in", { exact: true }).first()).toBeVisible();
    await synced(page, await syncNow(page));
  });

  test("Razorpay is connected by its key and synced", async ({ page }) => {
    test.setTimeout(10 * 60_000);
    await page.goto("/onboarding/plan");
    await page.getByRole("article", { name: "Razorpay" }).getByRole("link", { name: "Connect" }).click();
    await expect(page).toHaveURL(/\/sources\/new\/api\/razorpay\?plan=/);
    await page.getByLabel("Key ID").fill("rzp_test_cassette");
    await page.getByLabel("Key secret").fill("cassette-secret");
    await page.getByLabel("Read data from").fill("2026-01-01");
    await page.getByRole("button", { name: "Connect and test" }).click();
    await expect(page.getByText("Signed in: DCS can read your data.")).toBeVisible({ timeout: 60_000 });
    await synced(page, await syncNow(page));
  });

  test("O-03 ticks both, and O-05 follows the data to the toolkit", async ({ page }) => {
    test.setTimeout(10 * 60_000);
    await page.goto("/onboarding/plan");
    await expect(page.getByText("2 of 3 tools done")).toBeVisible();
    await expect(page.getByRole("article", { name: "HubSpot" }).getByText("Done", { exact: true })).toBeVisible();

    // the readiness profile comes with the first load; the toolkit has been assessed since sign-up
    const readiness = page.getByRole("listitem", { name: "Readiness" });
    await expect(async () => {
      await page.goto("/onboarding/status");
      await expect(readiness).toContainText("Done", { timeout: 3_000 });
    }).toPass({ timeout: 8 * 60_000, intervals: [10_000] });
    await expect(page.getByRole("listitem", { name: "Connected" })).toContainText("2 sources connected");
    await expect(page.getByRole("listitem", { name: "Toolkit ready" })).toContainText("Done");
  });

  test("T-01 offers Revenue by Month from Razorpay's payments", async ({ page }) => {
    test.setTimeout(6 * 60_000);
    const revenue = page.getByRole("article", { name: "Revenue by Month" });
    await expect(async () => {
      await page.goto("/toolkit/recommendation");
      await expect(revenue.getByRole("button", { name: /^Activate/ })).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 5 * 60_000, intervals: [5_000] });
  });
});
