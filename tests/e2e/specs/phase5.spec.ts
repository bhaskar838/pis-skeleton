/**
 * Phase 5's journey (P5-T13, plan §4): a new customer lists TallyPrime and the PostgreSQL behind its web shop on O-02;
 * O-03 plans DCS Bridge for the first and the database for the second. The office is beside the stack
 * (`office/compose.yml`): the owner pairs its computer with a code from S-07, lets DCS read Tally there, and connects
 * the two companies that are open; then S-04 reaches the shop's database through the shop's own SSH server, with a key
 * DCS made and a host key the owner confirmed. Both are read; O-03 ticks both, three financial years of vouchers are in
 * core (D-07), T-01 offers Revenue by Month from the shop's payments; staff see the computer in M-06 by what it reads
 * alone; and a computer that is removed is told so at once.
 *
 * The reference tools are imported and published by Phase 3's journey, which runs before this one on the same stack.
 */
import { expect, test, type Page } from "@playwright/test";

import { allowTally, COMPANIES, hostKey, letKeyIn, pairComputer, runAtShop, SHOP, SSH, BRIDGE_PAGE } from "../office/hands";
import { acceptDpa, addFromCatalog, setBooksCurrency, signUpCustomer, staffContext, synced } from "./helpers";

const CUSTOMER = "Arjun Traders Phase 5";
const STATE = "test-results/.auth/phase5.json";
const RUN_PAGE = /\/sources\/[0-9a-f-]{36}\/runs\/[0-9a-f-]{36}$/;

test.describe.configure({ mode: "serial" });
test.use({ actionTimeout: 60_000 }); // these tests may take minutes, but no field or button does

test("a new customer signs up, keeps its books in rupees and accepts the DPA", async ({ page }) => {
  await signUpCustomer(page, CUSTOMER, "phase5");
  await setBooksCurrency(page, "INR");
  await acceptDpa(page);
  await expect(page).toHaveURL(/\/onboarding\/tools$/);
  await page.context().storageState({ path: STATE });
});

test.describe("with the customer signed in", () => {
  test.use({ storageState: STATE });

  test("O-02 → O-03: DCS Bridge for Tally, the database for the web shop", async ({ page }) => {
    await page.goto("/onboarding/tools");
    await addFromCatalog(page, "TallyPrime");
    await addFromCatalog(page, "PostgreSQL");
    await page.getByRole("button", { name: "Make my plan" }).click();
    await expect(page).toHaveURL(/\/onboarding\/plan$/, { timeout: 30_000 });
    const tally = page.getByRole("article", { name: "TallyPrime" });
    await expect(tally).toContainText("DCS Bridge");
    await expect(tally.getByRole("link", { name: "Set up DCS Bridge" })).toBeVisible();
    const shop = page.getByRole("article", { name: "PostgreSQL" });
    await expect(shop).toContainText("Read its database");
    await expect(shop.getByRole("link", { name: "Connect the database" })).toBeVisible();
    await expect(page.getByText("0 of 2 tools done")).toBeVisible();
  });

  test("S-07: the computer is paired, and both Tally companies are read", async ({ page, context }) => {
    test.setTimeout(12 * 60_000);
    await page.goto("/onboarding/plan");
    await page.getByRole("article", { name: "TallyPrime" }).getByRole("link", { name: "Set up DCS Bridge" }).click();
    await expect(page).toHaveURL(/\/sources\/bridge\?plan=/);
    await page.getByRole("button", { name: "Make a pairing code" }).click();
    const pc = await context.newPage();
    await pairComputer(pc, await page.getByTestId("pairing-code").innerText());
    await allowTally(pc);

    const read: string[] = [];
    for (const company of COMPANIES) {
      if (read.length > 0) await page.goto("/sources/bridge");
      const show = page.getByRole("button", { name: "Show companies" });
      await expect(show).toBeVisible({ timeout: 90_000 }); // the page follows the computer by itself
      const open = page.getByRole("list", { name: "Companies open in Tally" });
      await expect(async () => {
        await page.getByRole("button", { name: /^(Show companies|Ask again)$/ }).click();
        await expect(open.getByRole("listitem")).toHaveCount(COMPANIES.length, { timeout: 15_000 });
      }).toPass({ timeout: 90_000 });
      await open.getByRole("button", { name: `Read ${company}`, exact: true }).click();
      const form = page.getByRole("form", { name: `Read ${company}`, exact: true });
      await form.getByLabel("Vouchers from (optional)").fill("2022-04-01");
      await form.getByRole("button", { name: "Start reading" }).click();
      await expect(page).toHaveURL(RUN_PAGE, { timeout: 60_000 });
      read.push(page.url().replace(/\/runs\/[^/]+$/, ""));
    }
    for (const source of read) await synced(page, source);
  });

  test("S-04: the shop's database, through the shop's SSH server", async ({ page, request }) => {
    test.setTimeout(12 * 60_000);
    await page.goto("/onboarding/plan");
    await page.getByRole("article", { name: "PostgreSQL" }).getByRole("link", { name: "Connect the database" }).click();
    await expect(page).toHaveURL(/\/sources\/new\/database\/postgres\?plan=/);
    await page.getByRole("radio", { name: "Through an SSH server of mine" }).check();
    await page.getByLabel("SSH server", { exact: true }).fill(SSH.host);
    await page.getByLabel("SSH port").fill(SSH.port);
    await page.getByLabel("SSH user").fill(SSH.user);
    await page.getByLabel("Host (required)").fill(SHOP.host);
    await page.getByLabel("Database (required)").fill(SHOP.database);
    await page.getByLabel("User", { exact: true }).fill(`dcs_reader_${Date.now()}`);
    await page.getByRole("button", { name: "Make a strong password" }).click();
    await page.getByRole("button", { name: "Show the password" }).click();
    await runAtShop(request, await page.getByLabel("Lines that make the user").innerText());
    await page.getByRole("button", { name: "Continue" }).click();

    // DCS made a key of its own, and signs in to no server its owner has not recognised
    await letKeyIn(request, await page.getByLabel("Line for authorized_keys").innerText({ timeout: 60_000 }));
    const test_ = page.getByRole("button", { name: "Test the sign-in" });
    await expect(test_).toBeDisabled();
    await page.getByRole("button", { name: "Show the server's host key" }).click();
    await expect(page.getByText(await hostKey(request))).toBeVisible({ timeout: 60_000 });
    await page.getByRole("button", { name: "It is the same: confirm" }).click();
    await test_.click({ timeout: 60_000 });
    await expect(page.getByText("Signed in: DCS can read your database.")).toBeVisible({ timeout: 60_000 });

    const tables = page.getByRole("list", { name: "Tables" });
    await expect(tables).toBeVisible({ timeout: 90_000 });
    for (const table of SHOP.tables) await tables.getByRole("checkbox", { name: table, exact: true }).check();
    await page.getByRole("button", { name: "Save tables" }).click();
    await page.getByRole("button", { name: "Sync now" }).click({ timeout: 30_000 });
    await expect(page).toHaveURL(RUN_PAGE, { timeout: 60_000 });
    await synced(page, page.url().replace(/\/runs\/[^/]+$/, ""));
  });

  test("O-03 ticks both; D-07 holds three years of vouchers; T-01 offers Revenue by Month", async ({ page }) => {
    test.setTimeout(12 * 60_000);
    await page.goto("/onboarding/plan");
    await expect(page.getByText("2 of 2 tools done")).toBeVisible();

    // thirty vouchers a year, three years, two companies: each once, though Tally gave both the same IDs; their thirteen
    // ledgers each, all customers and vendors; and the shop's payments and its orders' lines, which the database links
    const entities = page.getByRole("table", { name: "Entities" });
    await expect(async () => {
      await page.goto("/studio/model");
      await expect(entities.getByRole("row", { name: /^Journal entry / })).toContainText("180", { timeout: 3_000 });
      await expect(entities.getByRole("row", { name: /^Ledger account / })).toContainText("26", { timeout: 1_000 });
      await expect(entities.getByRole("row", { name: /^Party Party / })).toContainText("26", { timeout: 1_000 });
      await expect(entities.getByRole("row", { name: /^Payment / })).toContainText("60", { timeout: 1_000 });
      await expect(entities.getByRole("row", { name: /^Order line / })).toContainText("120", { timeout: 1_000 });
    }).toPass({ timeout: 8 * 60_000, intervals: [10_000] });

    const revenue = page.getByRole("article", { name: "Revenue by Month" });
    await expect(async () => {
      await page.goto("/toolkit/recommendation");
      await expect(revenue.getByRole("button", { name: /^Activate/ })).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 3 * 60_000, intervals: [5_000] });
  });

  test("M-06: staff see the computer and what it reads, never its owner's names for things", async ({ browser }) => {
    const ctx = await staffContext(browser);
    const staff = await ctx.newPage();
    await staff.goto("/");
    await staff.getByRole("link", { name: "Bridge agents" }).click();
    await expect(staff.getByRole("heading", { name: "Bridge agents" })).toBeVisible();
    await staff.getByLabel("Organisation").fill(CUSTOMER);
    await staff.getByRole("combobox", { name: /^State/ }).selectOption("online");
    await staff.getByRole("button", { name: "Filter", exact: true }).click();
    const computer = staff.getByRole("table", { name: "Paired computers" }).getByRole("row", { name: new RegExp(CUSTOMER) });
    await expect(computer).toHaveCount(1);
    await expect(computer).toContainText("Online");
    await expect(computer).toContainText("Tally");
    await expect(staff.getByRole("main")).not.toContainText(COMPANIES[1]);
    await ctx.close();
  });

  test("a computer removed in S-07 is told so at once, and reads nothing more", async ({ page, context }) => {
    const pc = await context.newPage();
    await pc.goto(BRIDGE_PAGE);
    await expect(pc.locator("#state")).toHaveText("Connected to DCS", { timeout: 30_000 });
    await page.goto("/sources/bridge");
    await page.getByRole("button", { name: "Remove this computer" }).click();
    await page.getByRole("button", { name: "Remove the computer" }).click();
    await expect(page.getByText("No computers paired yet")).toBeVisible({ timeout: 30_000 });
    await expect(pc.locator("#state")).toHaveText("Not paired", { timeout: 30_000 });
    await expect(pc.locator("#problem")).toContainText("Someone in your organisation removed this computer in DCS.");
    await expect(pc.locator("#resources")).toContainText("Tally"); // the owner's own list stays, for this organisation (ADR-0161)
  });
});
