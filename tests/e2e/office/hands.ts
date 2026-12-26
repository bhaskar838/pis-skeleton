/**
 * What the owner of the office (compose.yml) does outside DCS, for Phase 5's journey and demo: on the page of DCS
 * Bridge at the computer the books are on, and at the web shop's server.
 */
import { expect, type APIRequestContext, type Page } from "@playwright/test";

export const BRIDGE_PAGE = process.env.E2E_BRIDGE_PAGE ?? "http://127.0.0.1:18473/#office-page-key";
const DOOR = process.env.E2E_OFFICE_DOOR ?? "http://127.0.0.1:8022";
export const TALLY_PORT = "9100";
export const COMPANIES = ["Arjun Traders", "अर्जुन ट्रेडर्स (पुणे)"] as const;
/** The database as the shop's own network knows it, and the SSH server in front of it. */
export const SHOP = {
  host: "office-db",
  database: "shop",
  tables: ["customers", "invoices", "order_items", "orders", "payments"].map((table) => `public.${table}`),
};
export const SSH = { host: "office-door", port: "2222", user: "dcs" };

/** The code DCS showed, typed on the computer's own page: it connects within a moment. */
export async function pairComputer(pc: Page, code: string): Promise<void> {
  await pc.goto(BRIDGE_PAGE);
  await pc.getByLabel("Pairing code").fill(code);
  await pc.getByRole("button", { name: "Pair", exact: true }).click();
  await expect(pc.getByLabel("Pairing code")).toHaveValue("", { timeout: 30_000 }); // taken: it may have been another's
  await expect(pc.locator("#state")).toHaveText("Connected to DCS", { timeout: 60_000 });
}

/** The owner lets DCS read Tally, which runs on the same computer. */
export async function allowTally(pc: Page): Promise<void> {
  const form = pc.locator("details", { has: pc.locator("summary", { hasText: /^Tally$/ }) });
  await form.locator("summary").click();
  await form.getByLabel("Name, as DCS will show it").fill("Tally");
  await form.getByLabel("Tally's port").fill(TALLY_PORT);
  await form.getByRole("button", { name: "Let DCS read it" }).click();
  await expect(pc.locator("#resources")).toContainText("Tally", { timeout: 30_000 });
}

async function byHand(request: APIRequestContext, method: string, path: string, data?: string): Promise<string> {
  const answer = await request.fetch(`${DOOR}${path}`, { method, data });
  const said = await answer.text();
  expect(answer.ok(), `${method} ${path}: ${said}`).toBe(true);
  return said;
}

/** Runs the lines DCS shows at the database, as its owner. */
export const runAtShop = (request: APIRequestContext, sql: string) => byHand(request, "POST", "/sql", sql);
/** Puts DCS's line in the SSH user's `authorized_keys`. */
export const letKeyIn = (request: APIRequestContext, line: string) => byHand(request, "PUT", "/authorized_keys", line);
/** What the server itself says its host key is. */
export const hostKey = (request: APIRequestContext) => byHand(request, "GET", "/fingerprint");
