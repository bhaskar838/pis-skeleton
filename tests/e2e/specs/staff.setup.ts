/**
 * The staff account's first login, once per stack (Keycloak asks for a new password and TOTP enrolment on it, so it
 * can never happen twice): the console session is kept for every spec that works as staff (`staffContext`). Runs
 * before the journeys as Playwright's `staff` project; without E2E_STAFF_PASSWORD it is skipped, and so are they.
 */
import { existsSync } from "node:fs";

import { expect, test as setup } from "@playwright/test";

import { ADMIN_URL, STAFF_STATE, enrolTotp } from "./helpers";

setup.describe.configure({ retries: 0 });

setup("staff's first login: a new password and TOTP, then the console", async ({ browser }) => {
  const initial = process.env.E2E_STAFF_PASSWORD;
  setup.skip(!initial, "set E2E_STAFF_PASSWORD (DCS_KC_STAFF_PASSWORD from .env)");
  setup.skip(existsSync(STAFF_STATE), "signed in already in this run");
  const ctx = await browser.newContext({ baseURL: ADMIN_URL });
  const staff = await ctx.newPage();
  await staff.goto("/auth/sign-in");
  await staff.getByRole("button", { name: /staff SSO/i }).click();
  await staff.waitForURL(/keycloak\.localhost/);
  await staff.locator("#username").fill("staff@dcs.local");
  await staff.locator("#password").fill(initial ?? "");
  await staff.locator("#kc-login").click();
  // First login: Keycloak asks for a new password and TOTP enrolment (order depends on required-action priority).
  for (let step = 0; step < 3 && staff.url().includes("keycloak"); step++) {
    if (await staff.locator("#password-new").isVisible().catch(() => false)) {
      await staff.locator("#password-new").fill("Staff-Console-Pass-2026!");
      await staff.locator("#password-confirm").fill("Staff-Console-Pass-2026!");
      await staff.locator("input[type=submit], button[type=submit]").first().click();
    } else if (await staff.getByText(/unable to scan/i).isVisible().catch(() => false)) {
      await enrolTotp(staff);
    }
    await staff.waitForLoadState("domcontentloaded");
  }
  await staff.waitForURL(/localhost:3001\/$/);
  await expect(staff.getByRole("heading", { name: "Instrument cluster" })).toBeVisible();
  await ctx.storageState({ path: STAFF_STATE });
  await ctx.close();
});
