/**
 * Labels for the upload centre (S-05) and the dataset pages (D-01, D-02): upload states, live ingest steps, the
 * reason codes a file can be stopped with, and the column types of a profile (ADR-0021, ADR-0052).
 */
import type { Upload } from "@dcs/api-client";

export type UploadStatus = Upload["status"];
export type Tone = "neutral" | "primary" | "success" | "warning" | "danger";

export const UPLOAD_STATUS: Record<UploadStatus, { label: string; tone: Tone }> = {
  ticketed: { label: "Waiting to upload", tone: "neutral" },
  uploading: { label: "Uploading", tone: "primary" },
  uploaded: { label: "Received", tone: "primary" },
  ingesting: { label: "Processing", tone: "primary" },
  ingested: { label: "Ready", tone: "success" },
  duplicate: { label: "Already received", tone: "neutral" },
  quarantined: { label: "Needs attention", tone: "warning" },
  failed: { label: "Failed", tone: "danger" },
  expired: { label: "Expired", tone: "neutral" },
  cancelled: { label: "Cancelled", tone: "neutral" },
};

const TERMINAL: ReadonlySet<string> = new Set(["ingested", "duplicate", "quarantined", "failed", "expired", "cancelled"]);

export function isTerminal(status: string): boolean {
  return TERMINAL.has(status);
}

export function statusLabel(status: string): { label: string; tone: Tone } {
  return UPLOAD_STATUS[status as UploadStatus] ?? { label: status, tone: "neutral" };
}

/** Live steps of a running ingest (`ingest.status` events). */
export const STEP_LABELS: Record<string, string> = {
  begin: "Starting",
  land: "Storing the original",
  scan: "Checking for viruses",
  sniff: "Recognising the format",
  archive: "Unpacking the archive",
  documents: "Reading documents and images",
  restore: "Restoring database dumps",
  "restore-mssql": "Restoring SQL Server backups",
  parse: "Reading tables",
  manifest: "Recording what was found",
  finish: "Finishing",
};

export function stepLabel(step: string | null | undefined): string | undefined {
  return step ? (STEP_LABELS[step] ?? step) : undefined;
}

export interface ReasonText {
  title: string;
  help: string;
}

/** Why a file was stopped. Codes come from the ingest pipeline and the transfer hooks; texts never name the file. */
export const REASONS: Record<string, ReasonText> = {
  UNSUPPORTED_FORMAT: {
    title: "Format not supported yet",
    help: "We can't read this kind of file yet. Our team has been told and will follow up; the file is kept safely and nothing is lost.",
  },
  MALWARE_DETECTED: {
    title: "Virus found",
    help: "The virus scanner found malware in this file. It is quarantined and will not be read.",
  },
  ENCRYPTED_FILE: {
    title: "Password-protected file",
    help: "Remove the password (save an unprotected copy) and upload it again.",
  },
  CORRUPT_FILE: {
    title: "File is damaged",
    help: "The file could not be opened. Export it again from the program that made it and upload the new copy.",
  },
  EMPTY_FILE: { title: "File is empty", help: "The file has no content. Check that you picked the right file." },
  NO_TABLES_FOUND: {
    title: "No tables found",
    help: "We read the file but found no rows of data in it.",
  },
  UNKNOWN_ENCODING: {
    title: "Text encoding not recognised",
    help: "The text is in an encoding we can't detect. Save it as UTF-8 (\"CSV UTF-8\" in Excel) and upload it again.",
  },
  TOO_MANY_COLUMNS: {
    title: "Too many columns",
    help: "A table is wider than 16,384 columns, Excel's limit, so the file is probably not a table. Check the delimiter or export again.",
  },
  SHEET_TOO_LARGE: {
    title: "Worksheet too large",
    help: "A worksheet spans more cells than we can read in one go. Split it into smaller sheets or export it as CSV.",
  },
  IMAGE_TOO_LARGE: {
    title: "Image too large",
    help: "The image has more pixels, or more frames, than we read in one go. Scan or export it at a lower resolution (300 dpi is plenty for text), or split a multi-page TIFF into smaller files.",
  },
  STRUCTURE_TOO_COMPLEX: {
    title: "Structure too complex",
    help: "The data is nested too deeply, or in too many different shapes, to turn into tables. Export a flatter file (CSV, for example) or split it into smaller files.",
  },
  DATABASE_TOO_LARGE: {
    title: "Database too large to restore automatically",
    help: "The backup holds a database bigger than we restore automatically (50 GB of data). Our team has been told and will follow up; the file is kept safely and nothing is lost.",
  },
  UNSAFE_XML: {
    title: "XML with entity declarations",
    help: "The file declares XML entities or points to outside files, which we never process, for security. Export it again without a DTD or entity declarations.",
  },
  ARCHIVE_LIMIT_EXCEEDED: {
    title: "Archive too large or too deeply nested",
    help: "The archive holds too many files, expands far beyond its own size, or has archives nested too deep inside it. Upload its files separately, or in smaller archives.",
  },
  UNSAFE_ARCHIVE_ENTRY: {
    title: "Unsafe path in the archive",
    help: "Files in the archive have paths that point outside it (\"../\"), which we never extract, for security. Create the archive again from the folder itself.",
  },
  PARSE_FAILED: {
    title: "Reading stopped",
    help: "The reader stopped before it finished this file, sometimes because many files were being read at once. Run it again; if it stops again, our team will look at it.",
  },
  PARSE_TIMEOUT: {
    title: "Reading took too long",
    help: "The file took longer to read than one attempt may. Run it again later; if it stops again, split the file or ask us about it.",
  },
  PARSER_DISABLED: {
    title: "Paused on our side",
    help: "We have paused reading this kind of file for now. The file is kept safely: run it again once reading is back, nothing needs to be sent again.",
  },
  INTERNAL_ERROR: {
    title: "Something went wrong on our side",
    help: "Processing stopped because of an error on our side. We have been told; try again later.",
  },
  "size-mismatch": {
    title: "Upload incomplete",
    help: "The file we received is not the size your browser announced. Upload it again.",
  },
  "staging-missing": { title: "Upload lost", help: "The uploaded data could not be found. Upload the file again." },
  "transfer-size": {
    title: "Upload incomplete",
    help: "The transfer ended before the whole file arrived. Upload it again.",
  },
  "transfer-location": { title: "Upload refused", help: "The transfer did not arrive where expected. Upload the file again." },
  // SFTP drop (ADR-0037): why the gateway did not finish a file.
  "transfer-interrupted": {
    title: "Transfer interrupted",
    help: "The SFTP connection closed before the file was complete. Send the file again.",
  },
  "upload-too-large": {
    title: "File too large",
    help: "The file grew past the largest size we accept. Split it into smaller files, or ask us about a larger limit.",
  },
  "transfer-out-of-order": {
    title: "Transfer out of order",
    help: "The SFTP program wrote the file out of order or left gaps in it. Send it again; if this keeps happening, lower the number of parallel transfers in its settings.",
  },
  "transfer-failed": {
    title: "Transfer failed",
    help: "The file could not be stored because of an error on our side. Send it again later.",
  },
  "transfer-not-renamed": {
    title: "Transfer not finished",
    help: "The file was sent under a temporary name (.filepart or .partial) and never renamed, so the transfer did not finish. Send it again.",
  },
  "key-revoked": {
    title: "Key removed during the transfer",
    help: "The SFTP key that was sending this file was removed before the file was complete. Send it again with a key that is still registered.",
  },
};

export function reasonText(code: string | null | undefined): ReasonText | undefined {
  if (!code) return undefined;
  return REASONS[code] ?? { title: "Stopped", help: `Processing stopped (${code}).` };
}

/** The reason code stored on an upload (`error.code`). */
export function uploadReason(upload: Pick<Upload, "error">): string | undefined {
  const code = upload.error?.code;
  return typeof code === "string" ? code : undefined;
}

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${unit === 0 ? value : value.toFixed(value < 10 ? 1 : 0)} ${units[unit]}`;
}

/** Column types of a profile (ADR-0021, ADR-0052). */
export const TYPE_LABELS: Record<string, string> = {
  boolean: "Yes/No",
  integer: "Whole number",
  decimal: "Decimal",
  percentage: "Percentage",
  date: "Date",
  datetime: "Date & time",
  time: "Time",
  amount: "Amount",
  json: "JSON",
  text: "Text",
  empty: "Empty",
};

/** What a column holds, as profiling names it (ADR-0053). */
export const SEMANTIC_LABELS: Record<string, string> = {
  email: "E-mail",
  phone: "Phone",
  gstin: "GSTIN",
  pan: "PAN",
  ifsc: "IFSC",
  uuid: "UUID",
  url: "Web address",
  ip_address: "IP address",
  currency_code: "Currency code",
  aadhaar: "Aadhaar number",
  bank_account: "Bank account",
  pin_code: "PIN code",
  invoice_no: "Document number",
  sku: "Item code",
  enum: "A few fixed values",
  free_text: "Free text",
  person_name: "Person's name",
  party_name: "Customer, supplier or other party",
  address: "Address",
  date_of_birth: "Date of birth",
  sensitive_identifier: "Identity number",
  health: "Health information",
};

export function semanticLabel(semantic: string): string {
  return SEMANTIC_LABELS[semantic] ?? semantic.replaceAll("_", " ");
}

/** A column's PII class as a badge: personal data is masked before any prompt; sensitive data is never sent. */
export function piiBadge(pii: unknown): { label: string; tone: "warning" | "danger" } | undefined {
  const cls = typeof pii === "object" && pii !== null ? (pii as { class?: unknown }).class : undefined;
  if (cls === "pii") return { label: "Personal data", tone: "warning" };
  if (cls === "sensitive_pii") return { label: "Sensitive", tone: "danger" };
  return undefined;
}

const GRAINS: Record<string, string> = { second: "to the second", minute: "to the minute", hour: "hourly", day: "daily", month: "monthly", year: "yearly" };

export function grainLabel(granularity: string | null | undefined): string | undefined {
  return granularity ? GRAINS[granularity] : undefined;
}

/** An amount column's format: the decimal mark its values were read with. */
const AMOUNT_FORMATS: Record<string, string> = { decimal_point: "1,234.56", decimal_comma: "1.234,56" };

export function typeLabel(type: string): string {
  return TYPE_LABELS[type] ?? type;
}

/** "%d/%m/%Y" → "DD/MM/YYYY", for people rather than programmers. */
export function formatPattern(format: string | null | undefined): string | undefined {
  if (!format) return undefined;
  const amount = AMOUNT_FORMATS[format];
  if (amount) return amount;
  const parts: Record<string, string> = {
    "%Y": "YYYY", "%y": "YY", "%m": "MM", "%d": "DD", "%b": "Mon", "%H": "HH", "%I": "hh", "%M": "mm", "%S": "ss", "%p": "AM/PM",
  };
  return format.replace(/%[YymdbHIMSp]/g, (m) => parts[m] ?? m);
}

export function percent(part: number, whole: number): string {
  if (whole <= 0) return "0%";
  const share = (part / whole) * 100;
  if (share > 0 && share < 0.1) return "<0.1%";
  return `${share.toFixed(share < 10 ? 1 : 0)}%`;
}

/** A row locator as `[key, value]` pairs (`line=17,path=$.items[2]`); values with a comma or quote are JSON strings. */
export function locatorParts(locator: string): [string, string][] | undefined {
  const parts: [string, string][] = [];
  let i = 0;
  while (i < locator.length) {
    const eq = locator.indexOf("=", i);
    if (eq < 0) return undefined;
    const key = locator.slice(i, eq);
    if (!/^[a-z][a-z0-9_]*$/.test(key)) return undefined;
    let value: string;
    let next: number;
    if (locator[eq + 1] === '"') {
      let j = eq + 2;
      while (j < locator.length && locator[j] !== '"') j += locator[j] === "\\" ? 2 : 1;
      try {
        value = JSON.parse(locator.slice(eq + 1, j + 1)) as string;
      } catch {
        return undefined;
      }
      next = j + 1;
    } else {
      const comma = locator.indexOf(",", eq + 1);
      next = comma < 0 ? locator.length : comma;
      value = locator.slice(eq + 1, next);
    }
    if (next < locator.length && locator[next] !== ",") return undefined;
    parts.push([key, value]);
    i = next + 1;
  }
  return parts.length > 0 ? parts : undefined;
}

function sheetCells(where: string): string {
  const bang = where.lastIndexOf("!");
  return bang < 0 ? `Sheet ${where}` : `Sheet ${where.slice(0, bang)}, cells ${where.slice(bang + 1)}`;
}

// Locator keys shown as words (`rowid=7` → "Row ID 7"); others are shown as they are.
const LOCATOR_WORDS: Record<string, string> = {
  line: "line",
  path: "path",
  row: "row",
  rowid: "row ID",
  variable: "variable",
  message: "message",
  record: "record",
  value: "value",
  object: "object",
};

/**
 * Where a row came from: `line=17` → "Line 17", `sheet=Sales!A2:K2` → "Sheet Sales, cells A2:K2",
 * `line=4,path=$.items[2]` → "Line 4, path $.items[2]", `row=3,path=$.lines[0]` → "Row 3, path $.lines[0]",
 * `rowid=7` → "Row ID 7", `variable=sex,value=1` → "Variable sex, value 1".
 */
export function rowLocation(locator: string | null | undefined): string | undefined {
  if (!locator) return undefined;
  const parts = locatorParts(locator);
  if (!parts) return locator;
  return parts
    .map(([kind, where], n) => {
      if (kind === "sheet") return sheetCells(where);
      const word = LOCATOR_WORDS[kind] ?? kind;
      return `${n === 0 ? word.charAt(0).toUpperCase() + word.slice(1) : word} ${where}`;
    })
    .join(", ");
}

/**
 * A file inside an archive: `inner.zip!/data/sales.csv` in `bundle.zip` → "data/sales.csv in inner.zip in bundle.zip"
 * (`!/` is the boundary of an archive inside another).
 */
export function memberLocation(member: string, file?: string): string {
  const levels = member.split("!/").reverse();
  if (file) levels.push(file);
  return levels.join(" in ");
}

// How a fixed-width file's records were found (copybook parser, ADR-0033).
const RECORD_FRAMING: Record<string, string> = {
  fixed: "fixed-length records",
  rdw: "variable-length records (RDW)",
  lines: "one record per line",
};

// Keys shown in this order, from the outside in, before any other key (which keep the order they come in): Postgres
// stores the locator as jsonb, which orders keys by length, so "cells A1:H34" would come before "Sheet Members".
const LOCATION_ORDER = ["database", "schema", "sheet", "page", "table", "range"];

function locationRank(key: string): number {
  const rank = LOCATION_ORDER.indexOf(key);
  return rank < 0 ? LOCATION_ORDER.length : rank;
}

/**
 * Where a whole table sits in its file (the manifest's `source_locator`): the file first (an archive member with the
 * archives around it), then the place in it from the outside in.
 */
export function tableLocation(locator: Record<string, unknown> | null | undefined): string | undefined {
  if (!locator) return undefined;
  const parts: string[] = [];
  const member = locator.archive_member;
  const file = typeof locator.file === "string" && locator.file ? locator.file : undefined;
  if (typeof member === "string" && member) parts.push(memberLocation(member, file));
  else if (file) parts.push(file);
  const entries = Object.entries(locator).sort(([a], [b]) => locationRank(a) - locationRank(b));
  for (const [key, value] of entries) {
    if (value === null || value === undefined || typeof value === "object") continue;
    if (key === "archive_member" || key === "file") continue;
    if (key === "sheet") parts.push(`Sheet ${String(value)}`);
    else if (key === "range") parts.push(`cells ${String(value)}`);
    else if (key === "parent") parts.push(`child table of ${String(value)}`);
    else if (key === "content" && value === "text") parts.push("the text of the document");
    else if (key === "content" && value === "fields") parts.push("invoice or receipt fields found in the text");
    else if (key === "content" && value === "messages") parts.push("the messages' headers");
    else if (key === "record_length") parts.push(`${String(value)}-byte layout`);
    else if (key === "records" && typeof value === "string" && value in RECORD_FRAMING) {
      parts.push(RECORD_FRAMING[value] ?? value);
    } else parts.push(`${key.replace(/_/g, " ")} ${String(value)}`);
  }
  return parts.length > 0 ? parts.join(", ") : undefined;
}

/** A dataset's registry status, as its profile state (ADR-0021: the profile follows the data). */
export function datasetStatus(status: string): { label: string; tone: Tone } {
  if (status === "profiled") return { label: "Profiled", tone: "success" };
  if (status === "registered") return { label: "Profile pending", tone: "neutral" };
  if (status === "archived") return { label: "Archived", tone: "neutral" };
  return { label: status, tone: "neutral" };
}

const PARSERS: Record<string, string> = {
  delimited: "CSV / text",
  printed: "Printed report",
  spreadsheet: "Spreadsheet",
  structured: "JSON / XML / YAML",
  columnar: "Parquet / Avro / ORC / Arrow",
  statistical: "SPSS / Stata / SAS",
  sqlite: "SQLite",
  access: "Microsoft Access",
  dbf: "dBase / FoxPro",
  tally: "Tally",
  quickbooks: "QuickBooks IIF",
  bank: "Bank statement",
  documents: "Document",
  images: "Image (OCR)",
  email: "E-mail",
  contacts: "Contacts / calendar",
  copybook: "Fixed-width (copybook)",
  restore: "Database dump",
  mssql: "SQL Server backup",
  archive: "Archive",
};

export function parserLabel(parser: string | null | undefined): string {
  if (!parser) return "—";
  const name = parser.split("/")[0] ?? parser;
  return PARSERS[name] ?? name;
}

/** How a file reached us (`Upload.channel`); browser uploads need no label. */
export function channelLabel(channel: string | null | undefined): string | undefined {
  if (channel === "email") return "Sent by e-mail";
  if (channel === "sftp") return "Sent by SFTP";
  return undefined;
}

/**
 * Why the e-mail-in address refused the last message (ADR-0036). The sender gets the same reason in the bounce; the
 * texts never name the sender.
 */
export const MAIL_REFUSALS: Record<string, string> = {
  "address-disabled": "The address was turned off.",
  "org-not-active": "Your organisation was not active.",
  "consent-required": "No owner had accepted the data processing agreement yet.",
  malware: "The message carried a virus.",
  "message-too-large": "The message was larger than the size limit. Upload large files here instead.",
  "sender-not-verified": "The sender's domain could not prove the message came from it (SPF and DMARC failed).",
  "sender-not-allowed": "The sender is not a member of your organisation or on the allowed list.",
  "too-many-messages": "Too many messages arrived in one hour.",
};

export function mailRefusal(code: string | null | undefined): string | undefined {
  return code ? (MAIL_REFUSALS[code] ?? "The message was refused.") : undefined;
}
