/**
 * Phase 5 demo script (SPEC §13 P5, plan §5): Arjun Traders (the corpus' trader) lists TallyPrime, its old billing system
 * in Microsoft Access, and the PostgreSQL behind its web shop. O-03 plans DCS Bridge for the first two and the database
 * for the third. Not part of the E2E suite: `pnpm --filter @dcs/e2e demo phase5` against a fresh stack with the office
 * beside it (`make dev office`) where Phase 3's reference tools are published (its journey or demo first). Screenshots
 * go to docs/phases/assets/P5/; what each page said is printed.
 * - **S-07:** a pairing code, typed on the computer's own page; the two companies open in Tally; three financial years.
 * - **S-04:** the shop's database through its SSH server: DCS's own key, the server's host key confirmed, a user that can
 *   only read, the tables chosen.
 * - **D-07** has the vouchers and ledgers, and **T-01's** toolkit changes.
 * - **Removed:** the computer is disconnected at once, and its next sync says why nothing came.
 *
 * The computer here is Linux's: Access itself is read on Windows only (ADR-0179), so that tool stays planned.
 */
import { mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test, type Locator, type Page } from "@playwright/test";

import { allowTally, BRIDGE_PAGE, COMPANIES, hostKey, letKeyIn, pairComputer, runAtShop, SHOP, SSH } from "../office/hands";
import { acceptDpa, addFromCatalog, setBooksCurrency, signUpCustomer, synced } from "../specs/helpers";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const SHOTS = join(ROOT, "docs", "phases", "assets", "P5");
const STATE = "test-results/.auth/demo5.json";
const RUN_PAGE = /\/sources\/[0-9a-f-]{36}\/runs\/[0-9a-f-]{36}$/;
const sources: Record<string, string> = {};

test.use({ viewport: { width: 1440, height: 900 }, actionTimeout: 90_000 });
test.describe.configure({ mode: "serial" });

const shot = (page: Page, name: string) => page.screenshot({ path: join(SHOTS, `${name}.png`), fullPage: true });
const said = async (what: string, where: Locator) => console.log(`${what}: ${(await where.innerText()).replace(/\s+/g, " ").trim()}`);

test("Arjun Traders signs up: a wholesaler in India, books in rupees", async ({ page }) => {
  test.setTimeout(5 * 60_000);
  mkdirSync(SHOTS, { recursive: true });
  await signUpCustomer(page, "Arjun Traders", "demo5");
  await setBooksCurrency(page, "INR");
  await acceptDpa(page);
  await page.context().storageState({ path: STATE });
});

test.describe("with Arjun Traders signed in", () => {
  test.use({ storageState: STATE });

  test("O-02 → O-03: DCS Bridge for Tally and Access, the database for the web shop", async ({ page }) => {
    await page.goto("/onboarding/tools");
    for (const name of ["TallyPrime", "Microsoft Access", "PostgreSQL"]) await addFromCatalog(page, name);
    await shot(page, "01-o02-tools");
    await page.getByRole("button", { name: "Make my plan" }).click();
    await expect(page).toHaveURL(/\/onboarding\/plan$/, { timeout: 30_000 });
    await expect(page.getByRole("article")).toHaveCount(3);
    await shot(page, "02-o03-plan");
    for (const item of await page.getByRole("article").all()) await said("O-03", item);
  });

  test("S-07: the computer is paired, and both companies are read", async ({ page, context }) => {
    test.setTimeout(15 * 60_000);
    await page.goto("/toolkit/recommendation");
    await shot(page, "03-t01-before");
    await page.goto("/onboarding/plan");
    await page.getByRole("article", { name: "TallyPrime" }).getByRole("link", { name: "Set up DCS Bridge" }).click();
    await expect(page.getByRole("heading", { name: "DCS Bridge", level: 1 })).toBeVisible();
    await shot(page, "04-s07-no-computer");
    const pc = await context.newPage();
    await pc.goto(BRIDGE_PAGE);
    await expect(pc.locator("#state")).toHaveText("Not paired");
    await shot(pc, "05-computer-not-paired");
    await page.getByRole("button", { name: "Make a pairing code" }).click();
    const code = await page.getByTestId("pairing-code").innerText();
    const started = Date.now();
    await pairComputer(pc, code);
    console.log(`paired and connected ${Date.now() - started} ms after the code was typed`);
    await allowTally(pc);
    await expect(page.getByRole("button", { name: "Show companies" })).toBeVisible({ timeout: 90_000 });
    console.log(`S-07 shows Tally ready after ${Math.round((Date.now() - started) / 1000)} s`);
    await shot(pc, "06-computer-paired");

    for (const company of COMPANIES) {
      if (sources.first) await page.goto("/sources/bridge");
      const open = page.getByRole("list", { name: "Companies open in Tally" });
      await page.getByRole("button", { name: "Show companies" }).click();
      await expect(open.getByRole("listitem")).toHaveCount(COMPANIES.length, { timeout: 60_000 });
      if (!sources.first) await shot(page, "07-s07-companies");
      await open.getByRole("button", { name: `Read ${company}`, exact: true }).click();
      const form = page.getByRole("form", { name: `Read ${company}`, exact: true });
      await form.getByLabel("Vouchers from (optional)").fill("2022-04-01");
      await form.getByRole("button", { name: "Start reading" }).click();
      await expect(page).toHaveURL(RUN_PAGE, { timeout: 60_000 });
      sources[sources.first ? "second" : "first"] = page.url().replace(/\/runs\/[^/]+$/, "");
    }
    for (const source of [sources.first, sources.second]) {
      await synced(page, source!);
      await said("S-08", page.getByRole("table", { name: "Sync history" }));
    }
    await shot(page, "08-s08-company-synced");
  });

  test("S-04: the shop's database, through its SSH server", async ({ page, request }) => {
    test.setTimeout(12 * 60_000);
    await page.goto("/onboarding/plan");
    await page.getByRole("article", { name: "PostgreSQL" }).getByRole("link", { name: "Connect the database" }).click();
    await page.getByRole("radio", { name: "Through an SSH server of mine" }).check();
    await page.getByLabel("SSH server", { exact: true }).fill(SSH.host);
    await page.getByLabel("SSH port").fill(SSH.port);
    await page.getByLabel("SSH user").fill(SSH.user);
    await page.getByLabel("Host (required)").fill(SHOP.host);
    await page.getByLabel("Database (required)").fill(SHOP.database);
    await page.getByLabel("User", { exact: true }).fill(`dcs_reader_${Date.now()}`);
    await page.getByRole("button", { name: "Make a strong password" }).click();
    await shot(page, "09-s04-where-it-is");
    await page.getByRole("button", { name: "Show the password" }).click();
    await runAtShop(request, await page.getByLabel("Lines that make the user").innerText());
    await page.getByRole("button", { name: "Continue" }).click();
    await letKeyIn(request, await page.getByLabel("Line for authorized_keys").innerText({ timeout: 60_000 }));
    await page.getByRole("button", { name: "Show the server's host key" }).click();
    await expect(page.getByText(await hostKey(request))).toBeVisible({ timeout: 60_000 });
    await shot(page, "10-s04-host-key");
    await page.getByRole("button", { name: "It is the same: confirm" }).click();
    await page.getByRole("button", { name: "Test the sign-in" }).click({ timeout: 60_000 });
    await expect(page.getByText("Signed in: DCS can read your database.")).toBeVisible({ timeout: 60_000 });
    const tables = page.getByRole("list", { name: "Tables" });
    await expect(tables).toBeVisible({ timeout: 90_000 });
    for (const table of SHOP.tables) await tables.getByRole("checkbox", { name: table, exact: true }).check();
    await shot(page, "11-s04-tables");
    await page.getByRole("button", { name: "Save tables" }).click();
    await page.getByRole("button", { name: "Sync now" }).click({ timeout: 30_000 });
    await expect(page).toHaveURL(RUN_PAGE, { timeout: 60_000 });
    sources.shop = page.url().replace(/\/runs\/[^/]+$/, "");
    await synced(page, sources.shop);
    await shot(page, "12-s08-shop-synced");
  });

  test("D-07 has the vouchers and ledgers, and T-01's toolkit changed", async ({ page }) => {
    test.setTimeout(15 * 60_000);
    const entities = page.getByRole("table", { name: "Entities" });
    await expect(async () => {
      await page.goto("/studio/model");
      await expect(entities.getByRole("row", { name: /^Journal entry / })).toContainText("180", { timeout: 3_000 });
      await expect(entities.getByRole("row", { name: /^Ledger account / })).toContainText("26", { timeout: 1_000 });
      await expect(entities.getByRole("row", { name: /^Payment / })).toContainText("60", { timeout: 1_000 });
    }).toPass({ timeout: 8 * 60_000, intervals: [10_000] });
    await shot(page, "13-d07-model");
    for (const row of await entities.getByRole("row").all()) {
      const text = (await row.innerText()).replace(/\s+/g, " ");
      if (/ [1-9][\d,]* /.test(text)) console.log(`D-07: ${text}`);
    }
    await expect(async () => {
      await page.goto("/toolkit/recommendation");
      await expect(
        page.getByRole("article", { name: "Revenue by Month" }).getByRole("button", { name: /^Activate/ }),
      ).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 5 * 60_000, intervals: [5_000] });
    await shot(page, "14-t01-after");
    await page.goto("/onboarding/plan");
    await shot(page, "15-o03-progress");
  });

  test("removed in S-07, the computer is disconnected at once, and its next sync says why", async ({ page, context }) => {
    test.setTimeout(5 * 60_000);
    const pc = await context.newPage();
    await pc.goto(BRIDGE_PAGE);
    await page.goto("/sources/bridge");
    await page.getByRole("button", { name: "Remove this computer" }).click();
    await shot(page, "16-s07-remove");
    const started = Date.now();
    await page.getByRole("button", { name: "Remove the computer" }).click();
    await expect(pc.locator("#state")).toHaveText("Not paired", { timeout: 30_000 });
    console.log(`the computer's page says so ${Date.now() - started} ms after the click`);
    await shot(pc, "17-computer-removed");
    await page.goto(sources.first!);
    await shot(page, "18-s08-no-computer");
    await said("S-08 without its computer", page.getByRole("main"));
  });
});
