import { existsSync, readFileSync } from "node:fs";
import { crc32, deflateRawSync } from "node:zlib";

import { expect, test, type Browser, type BrowserContext, type Page } from "@playwright/test";
import { TOTP } from "otpauth";

const MAILPIT = process.env.E2E_MAILPIT_URL ?? "http://localhost:8025";

export function uniqueEmail(prefix: string): string {
  return `${prefix}.${Date.now()}.${Math.floor(Math.random() * 1e6)}@example.test`;
}

export const PASSWORD = "Correct-Horse-Battery-9";

/** Latest e-mail to `to` from Mailpit (dev SMTP sink). */
export async function latestMail(to: string, subjectIncludes: string): Promise<{ text: string }> {
  for (let i = 0; i < 30; i++) {
    const res = await fetch(`${MAILPIT}/api/v1/search?query=${encodeURIComponent(`to:"${to}"`)}`);
    const list = (await res.json()) as { messages: { ID: string; Subject: string }[] };
    const hit = list.messages.find((m) => m.Subject.includes(subjectIncludes));
    if (hit) {
      const msg = (await (await fetch(`${MAILPIT}/api/v1/message/${hit.ID}`)).json()) as { Text: string };
      return { text: msg.Text };
    }
    await new Promise((r) => setTimeout(r, 1000));
  }
  throw new Error(`no mail to ${to} with subject containing "${subjectIncludes}"`);
}

export function firstLink(text: string, contains: string): string {
  const match = text.match(new RegExp(`https?://\\S*${contains}\\S*`));
  if (!match) throw new Error(`no link containing ${contains}`);
  return match[0].replace(/&amp;/g, "&");
}

/** Keycloak registration form (default or Keycloakify theme — both keep the standard field ids). */
export async function registerOnKeycloak(page: Page, email: string): Promise<void> {
  await page.locator("#email").fill(email);
  await page.locator("#password").fill(PASSWORD);
  await page.locator("#password-confirm").fill(PASSWORD);
  const first = page.locator("#firstName");
  if (await first.isVisible()) await first.fill("Asha");
  const last = page.locator("#lastName");
  if (await last.isVisible()) await last.fill("Rao");
  await page.locator("input[type=submit], button[type=submit]").first().click();
}

/** Complete Keycloak's "verify email" step by opening the link from Mailpit. */
export async function verifyEmail(page: Page, email: string): Promise<void> {
  const mail = await latestMail(email, "erif");
  await page.goto(firstLink(mail.text, "action-token"));
  const proceed = page.getByRole("link", { name: /click here to proceed|back to application/i });
  if (await proceed.isVisible().catch(() => false)) await proceed.click();
}

/** Enrol TOTP on Keycloak's CONFIGURE_TOTP page and return the secret for later codes. */
export async function enrolTotp(page: Page): Promise<string> {
  const scan = page.getByText(/unable to scan/i);
  const password = page.locator("#password");
  await expect(scan.or(password)).toBeVisible();
  if (await password.isVisible()) {
    // Some Keycloak configurations re-confirm the password before adding a factor.
    await password.fill(PASSWORD);
    await page.locator("input[type=submit], button[type=submit]").first().click();
  }
  await scan.click();
  const secretText = (await page.locator("#kc-totp-secret-key").innerText()).replace(/\s+/g, "");
  const totp = new TOTP({ secret: secretText, digits: 6, period: 30 });
  await page.locator("#totp").fill(totp.generate());
  await page.locator("input[type=submit], button[type=submit]").first().click();
  return secretText;
}

export async function signInOnKeycloak(page: Page, email: string): Promise<void> {
  await page.locator("#username").fill(email);
  await page.locator("#password").fill(PASSWORD);
  await page.locator("input[type=submit], button[type=submit]").first().click();
}

export async function expectNav(page: Page, visible: string[], hidden: string[]): Promise<void> {
  const nav = page.getByRole("navigation", { name: "Main" });
  for (const label of visible) await expect(nav.getByText(label, { exact: true })).toBeVisible();
  for (const label of hidden) await expect(nav.getByText(label, { exact: true })).toHaveCount(0);
}

/** A new customer: sign-up, e-mail check and MFA enrolment, until the organisation is provisioned (home says active). */
export async function signUpCustomer(page: Page, company: string, emailPrefix: string): Promise<string> {
  const email = uniqueEmail(emailPrefix);
  await page.goto("/auth/sign-up");
  await page.getByLabel("Company name").fill(company);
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
  await expect(page.getByText("active", { exact: true })).toBeVisible({ timeout: 60_000 });
  return email;
}

/** The onboarding's first step with the currency of the books: the mapping writes amounts only in a known currency. */
export async function setBooksCurrency(page: Page, currency: string): Promise<void> {
  await page.goto("/onboarding/profile");
  await page.getByLabel("Currency of your books").selectOption(currency);
  await page.getByRole("button", { name: "Save and continue" }).click();
  await expect(page).toHaveURL(/\/onboarding\/consent$/, { timeout: 30_000 });
}

/** Accept the data processing agreement (no file is taken before it). */
export async function acceptDpa(page: Page): Promise<void> {
  await page.goto("/onboarding/consent");
  await page.getByRole("checkbox", { name: /I accept the data processing agreement/ }).check();
  await page.getByRole("button", { name: /Accept and continue|Save/ }).click();
  await expect(page).not.toHaveURL(/\/onboarding\/consent$/, { timeout: 30_000 });
}

/** O-02: a system found in the catalog and put on the list. */
export async function addFromCatalog(page: Page, name: string): Promise<void> {
  await page.getByLabel("Find a tool").fill(name);
  await page.getByRole("button", { name: "Search", exact: true }).click();
  const add = page.getByRole("list", { name: "Found" }).getByRole("button", { name: `Add ${name}`, exact: true });
  await expect(add).toBeVisible({ timeout: 15_000 });
  await add.click();
}

/** The source's sync history shows a finished sync ("Done"), read again until it does. */
export async function synced(page: Page, sourceUrl: string): Promise<void> {
  await expect(async () => {
    await page.goto(`${sourceUrl}?tab=history`);
    await expect(page.getByRole("table", { name: "Sync history" }).getByText("Done", { exact: true }).first()).toBeVisible({
      timeout: 3_000,
    });
  }).toPass({ timeout: 6 * 60_000, intervals: [5_000] });
}

/** Choose files in the upload centre once React has hydrated its input (a change before that is lost). */
export async function chooseFile(page: Page, file: string | string[]): Promise<void> {
  const input = page.getByLabel("Choose files to upload");
  await input.evaluate((el) => new Promise<void>((done) => {
    const ready = () => Object.keys(el).some((key) => key.startsWith("__reactProps"));
    const wait = () => (ready() ? done() : setTimeout(wait, 50));
    wait();
  }));
  await input.setInputFiles(file);
}

/** A ZIP of the given members, deflated, with UTF-8 names (APPNOTE 6.3: local headers, central directory, end). */
export function zip(entries: { name: string; data: Buffer }[]): Buffer {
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

/**
 * A one-sheet workbook (SpreadsheetML, ECMA-376): every cell an inline string, as a CSV's cells are text. Enough
 * for the parse worker, which reads the sheet's cells and its name.
 */
export function xlsx(sheet: string, rows: string[][]): Buffer {
  const esc = (v: string) => v.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const column = (i: number): string => (i < 26 ? "" : column(Math.floor(i / 26) - 1)) + String.fromCharCode(65 + (i % 26));
  const MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main";
  const REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships";
  const PKG = "http://schemas.openxmlformats.org/package/2006/relationships";
  const xml = (body: string) => Buffer.from(`<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n${body}`, "utf8");
  const cells = rows
    .map((row, r) => {
      const cs = row.map((v, c) => `<c r="${column(c)}${r + 1}" t="inlineStr"><is><t xml:space="preserve">${esc(v)}</t></is></c>`);
      return `<row r="${r + 1}">${cs.join("")}</row>`;
    })
    .join("");
  return zip([
    {
      name: "[Content_Types].xml",
      data: xml(
        `<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">` +
          `<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>` +
          `<Default Extension="xml" ContentType="application/xml"/>` +
          `<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>` +
          `<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>` +
          `</Types>`,
      ),
    },
    {
      name: "_rels/.rels",
      data: xml(`<Relationships xmlns="${PKG}"><Relationship Id="rId1" Type="${REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>`),
    },
    {
      name: "xl/workbook.xml",
      data: xml(`<workbook xmlns="${MAIN}" xmlns:r="${REL}"><sheets><sheet name="${esc(sheet)}" sheetId="1" r:id="rId1"/></sheets></workbook>`),
    },
    {
      name: "xl/_rels/workbook.xml.rels",
      data: xml(`<Relationships xmlns="${PKG}"><Relationship Id="rId1" Type="${REL}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>`),
    },
    { name: "xl/worksheets/sheet1.xml", data: xml(`<worksheet xmlns="${MAIN}"><sheetData>${cells}</sheetData></worksheet>`) },
  ]);
}

export const ADMIN_URL = process.env.E2E_ADMIN_URL ?? "http://localhost:3001";
export const STAFF_STATE = "test-results/.auth/staff.json";

/** The Workbench of a dataset, from the mapping list (D-03). */
export async function openWorkbench(page: Page, name: string): Promise<void> {
  await page.goto("/studio/mapping");
  await page.getByRole("table", { name: "Mapped datasets" }).getByRole("link", { name, exact: true }).first().click();
  await expect(page.getByLabel("Column to field links").locator(".react-flow__node").first()).toBeVisible();
}

/** D-03: accept the version shown, and wait until it is the live one. */
export async function acceptVersion(page: Page, version: number): Promise<void> {
  await page.getByRole("button", { name: `Accept version ${version}` }).click();
  const link = page.getByRole("navigation", { name: "Versions" }).getByRole("link", { name: new RegExp(`v${version}`) });
  await expect(link).toContainText("Live", { timeout: 60_000 });
}

/** D-03: the canvas's field nodes in words ("field 100 %, …"). */
export async function linkSummary(page: Page): Promise<string> {
  const nodes = page.getByLabel("Column to field links").locator('.react-flow__node[data-id^="f:"]');
  const texts = await nodes.allInnerTexts();
  return texts.map((t) => t.replace(/\s+/g, " ").trim()).join(", ");
}

/** A tool image `scripts/push_tools.sh` pushed and signed: what M-09 imports. */
export interface Pushed {
  repository: string;
  digest: string;
}

export const TOOLS_FILE = process.env.E2E_TOOLS_FILE ?? "tools.jsonl";

/** The tools in TOOLS_FILE (`scripts/push_tools.sh localhost:5000 [tool folder ...] > tools.jsonl`). */
export function pushedTools(): Pushed[] {
  if (!existsSync(TOOLS_FILE)) return [];
  return readFileSync(TOOLS_FILE, "utf8")
    .split(/\r?\n/)
    .filter((line) => line.trim())
    .map((line) => JSON.parse(line) as Pushed);
}

/**
 * M-09: import a pushed tool version by repository and digest, wait for its contract test to pass in the sandbox
 * (it starts on its own) and publish it (ADR-0111, ADR-0112). A version imported or published before is left as it is.
 */
export async function publishTool(staff: Page, pushed: Pushed[], id: string, version: string): Promise<void> {
  const tool = pushed.find((p) => p.repository === `tools/${id}`);
  expect(tool, `${id} in ${TOOLS_FILE}`).toBeDefined();
  const page = `/tools/${encodeURIComponent(id)}/${version}`;
  await staff.goto("/tools");
  await staff.getByLabel("Repository").fill(tool!.repository);
  await staff.getByLabel("Digest").fill(tool!.digest);
  await staff.getByRole("button", { name: "Import" }).click();
  await expect(async () => {
    expect(staff.url().endsWith(page) || (await staff.getByText(/imported already/).isVisible())).toBe(true);
  }).toPass({ timeout: 60_000 });
  await staff.goto(page);
  const publish = staff.getByRole("button", { name: "Publish" });
  const published = staff.getByText("Published", { exact: true }).first();
  await expect(async () => {
    await staff.reload();
    await expect(publish.or(published)).toBeVisible({ timeout: 2_000 });
  }).toPass({ timeout: 15 * 60_000, intervals: [5_000] });
  if (await publish.isVisible()) await publish.click();
  await expect(published).toBeVisible({ timeout: 30_000 });
}

/** The staff console, signed in by `staff.setup.ts`; the test is skipped when that did not run (no staff password). */
export async function staffContext(browser: Browser): Promise<BrowserContext> {
  test.skip(!existsSync(STAFF_STATE), "the staff setup did not sign in (set E2E_STAFF_PASSWORD)");
  return browser.newContext({ baseURL: ADMIN_URL, storageState: STAFF_STATE });
}
