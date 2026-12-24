import { describe, expect, it } from "vitest";

import { nearEnd, windowRange } from "./grid";
import {
  channelLabel,
  datasetStatus,
  formatBytes,
  formatPattern,
  grainLabel,
  isTerminal,
  MAIL_REFUSALS,
  mailRefusal,
  memberLocation,
  parserLabel,
  percent,
  piiBadge,
  reasonText,
  REASONS,
  rowLocation,
  semanticLabel,
  statusLabel,
  stepLabel,
  tableLocation,
  typeLabel,
  UPLOAD_STATUS,
  uploadReason,
} from "./ingest";

// Reason codes the backend can store on an upload (parse_worker.contracts, the tus hooks and the SFTP gateway's
// SftpCancelReason plus key-revoked).
const BACKEND_REASONS = [
  "UNSUPPORTED_FORMAT", "MALWARE_DETECTED", "ENCRYPTED_FILE", "CORRUPT_FILE", "EMPTY_FILE", "INTERNAL_ERROR",
  "NO_TABLES_FOUND", "UNKNOWN_ENCODING", "TOO_MANY_COLUMNS", "SHEET_TOO_LARGE", "IMAGE_TOO_LARGE", "STRUCTURE_TOO_COMPLEX", "UNSAFE_XML", "DATABASE_TOO_LARGE",
  "PARSER_DISABLED",
  "ARCHIVE_LIMIT_EXCEEDED", "UNSAFE_ARCHIVE_ENTRY", "size-mismatch", "staging-missing", "transfer-size", "transfer-location",
  "transfer-interrupted", "upload-too-large", "transfer-out-of-order", "transfer-failed", "transfer-not-renamed", "key-revoked",
];

describe("upload labels", () => {
  it("labels every status and knows which are final", () => {
    expect(Object.keys(UPLOAD_STATUS)).toHaveLength(10);
    expect(statusLabel("ingested")).toEqual({ label: "Ready", tone: "success" });
    expect(statusLabel("quarantined").tone).toBe("warning");
    expect(statusLabel("something-new")).toEqual({ label: "something-new", tone: "neutral" });
    for (const s of ["ingested", "duplicate", "quarantined", "failed", "expired", "cancelled"]) expect(isTerminal(s)).toBe(true);
    for (const s of ["ticketed", "uploading", "uploaded", "ingesting"]) expect(isTerminal(s)).toBe(false);
  });

  it("explains every reason code without naming the file", () => {
    for (const code of BACKEND_REASONS) {
      const text = REASONS[code];
      expect(text?.title, code).toBeTruthy();
      expect(text?.help, code).toBeTruthy();
    }
    expect(reasonText("UNKNOWN_ENCODING")?.help).toMatch(/UTF-8/);
    expect(reasonText("TOO_MANY_COLUMNS")?.help).toMatch(/16,384/);
    expect(reasonText("SHEET_TOO_LARGE")?.title).toBe("Worksheet too large");
    expect(reasonText("NEW_CODE")).toEqual({ title: "Stopped", help: "Processing stopped (NEW_CODE)." });
    expect(reasonText(undefined)).toBeUndefined();
    expect(uploadReason({ error: { code: "EMPTY_FILE" } })).toBe("EMPTY_FILE");
    expect(uploadReason({ error: { code: 7 } })).toBeUndefined();
    expect(uploadReason({ error: null })).toBeUndefined();
  });

  it("labels live steps", () => {
    expect(stepLabel("scan")).toBe("Checking for viruses");
    expect(stepLabel("archive")).toBe("Unpacking the archive");
    expect(stepLabel("documents")).toBe("Reading documents and images");
    expect(stepLabel("restore")).toBe("Restoring database dumps");
    expect(stepLabel("restore-mssql")).toBe("Restoring SQL Server backups");
    expect(stepLabel("later-step")).toBe("later-step");
    expect(stepLabel(null)).toBeUndefined();
  });
});

describe("formatting", () => {
  it("formats sizes, shares and patterns", () => {
    expect(formatBytes(null)).toBe("—");
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(1536)).toBe("1.5 KB");
    expect(formatBytes(25 * 1024 * 1024)).toBe("25 MB");
    expect(formatBytes(3 * 1024 ** 5)).toBe("3072 TB");
    expect(percent(0, 0)).toBe("0%");
    expect(percent(1, 10_000)).toBe("<0.1%");
    expect(percent(5, 100)).toBe("5.0%");
    expect(percent(50, 100)).toBe("50%");
    expect(formatPattern("%d/%m/%Y")).toBe("DD/MM/YYYY");
    expect(formatPattern("%m/%d/%Y %I:%M %p")).toBe("MM/DD/YYYY hh:mm AM/PM");
    expect(formatPattern("%d-%b-%y")).toBe("DD-Mon-YY");
    expect(formatPattern("ISO 8601")).toBe("ISO 8601");
    expect(formatPattern("decimal_comma")).toBe("1.234,56");
    expect(formatPattern("decimal_point")).toBe("1,234.56");
    expect(formatPattern(null)).toBeUndefined();
  });

  it("labels types, parsers and dataset states", () => {
    expect(typeLabel("datetime")).toBe("Date & time");
    expect(typeLabel("amount")).toBe("Amount");
    expect(typeLabel("json")).toBe("JSON");
    expect(semanticLabel("gstin")).toBe("GSTIN");
    expect(semanticLabel("new_kind")).toBe("new kind");
    expect(piiBadge({ class: "pii" })).toEqual({ label: "Personal data", tone: "warning" });
    expect(piiBadge({ class: "sensitive_pii" })?.label).toBe("Sensitive");
    expect(piiBadge({ class: "none" })).toBeUndefined();
    expect(piiBadge("pii")).toBeUndefined();
    expect(grainLabel("month")).toBe("monthly");
    expect(grainLabel(null)).toBeUndefined();
    expect(typeLabel("geo")).toBe("geo");
    expect(parserLabel("delimited/1")).toBe("CSV / text");
    expect(parserLabel("printed/1")).toBe("Printed report");
    expect(parserLabel("spreadsheet/2")).toBe("Spreadsheet");
    expect(parserLabel("structured/1")).toBe("JSON / XML / YAML");
    expect(parserLabel("columnar/1")).toBe("Parquet / Avro / ORC / Arrow");
    expect(parserLabel("statistical/1")).toBe("SPSS / Stata / SAS");
    expect(parserLabel("sqlite/1")).toBe("SQLite");
    expect(parserLabel("access/1")).toBe("Microsoft Access");
    expect(parserLabel("dbf/1")).toBe("dBase / FoxPro");
    expect(parserLabel("tally/1")).toBe("Tally");
    expect(parserLabel("quickbooks/1")).toBe("QuickBooks IIF");
    expect(parserLabel("bank/1")).toBe("Bank statement");
    expect(parserLabel("documents/1")).toBe("Document");
    expect(parserLabel("images/1")).toBe("Image (OCR)");
    expect(parserLabel("email/1")).toBe("E-mail");
    expect(parserLabel("contacts/1")).toBe("Contacts / calendar");
    expect(parserLabel("copybook/1")).toBe("Fixed-width (copybook)");
    expect(parserLabel("restore/1")).toBe("Database dump");
    expect(parserLabel("mssql/1")).toBe("SQL Server backup");
    expect(parserLabel("pdf/1")).toBe("pdf");
    expect(parserLabel(null)).toBe("—");
    expect(datasetStatus("profiled")).toEqual({ label: "Profiled", tone: "success" });
    expect(datasetStatus("registered").label).toBe("Profile pending");
    expect(datasetStatus("archived").label).toBe("Archived");
    expect(datasetStatus("other").label).toBe("other");
  });

  it("says where rows and tables came from", () => {
    expect(rowLocation("line=17")).toBe("Line 17");
    expect(rowLocation("sheet=Sales!A2:K2")).toBe("Sheet Sales, cells A2:K2");
    expect(rowLocation("sheet=Q1!Plan!B3:C3")).toBe("Sheet Q1!Plan, cells B3:C3");
    expect(rowLocation("sheet=Notes")).toBe("Sheet Notes");
    expect(rowLocation("page=4")).toBe("Page 4");
    expect(rowLocation("row=3,path=$.lines[0]")).toBe("Row 3, path $.lines[0]");
    expect(rowLocation("rowid=7")).toBe("Row ID 7");
    expect(rowLocation("message=12")).toBe("Message 12");
    expect(rowLocation("record=12")).toBe("Record 12");
    expect(rowLocation("variable=sex,value=1")).toBe("Variable sex, value 1");
    expect(rowLocation("object=orders")).toBe("Object orders");
    expect(rowLocation("free text")).toBe("free text");
    expect(rowLocation("path=$.orders[0]")).toBe("Path $.orders[0]");
    expect(rowLocation("line=4,path=$.items[2]")).toBe("Line 4, path $.items[2]");
    expect(rowLocation("path=/orders/order[3]/line[1]")).toBe("Path /orders/order[3]/line[1]");
    expect(rowLocation(`path="$['a,b'][0]"`)).toBe("Path $['a,b'][0]");
    expect(rowLocation(`path="$['say \\"hi\\"']"`)).toBe(`Path $['say "hi"']`);
    expect(rowLocation('sheet="Q1, Plan!A2:B2"')).toBe("Sheet Q1, Plan, cells A2:B2");
    expect(rowLocation('path="unterminated')).toBe('path="unterminated');
    expect(rowLocation("line=1;x")).toBe("Line 1;x");
    expect(rowLocation("Line=1")).toBe("Line=1");
    expect(rowLocation('path="a"x')).toBe('path="a"x');
    expect(rowLocation(null)).toBeUndefined();
    expect(tableLocation({ sheet: "Jan", range: "A3:K412" })).toBe("Sheet Jan, cells A3:K412");
    expect(tableLocation({ first_line: 2, nested: { a: 1 }, none: null })).toBe("first line 2");
    expect(tableLocation({ table: "customers" })).toBe("table customers");
    expect(tableLocation({ database: "erp", schema: "sales", table: "orders" })).toBe(
      "database erp, schema sales, table orders",
    ); // a restored dump's table (ADR-0034)
    expect(tableLocation({ schema: "dbo", table: "customers" })).toBe("schema dbo, table customers"); // a SQL Server backup's
    expect(tableLocation({ path: "$.data[*].lines[*]", parent: "data" })).toBe("path $.data[*].lines[*], child table of data");
    expect(tableLocation({ file: "bundle.zip", archive_member: "data/sales.csv", first_line: 1 })).toBe(
      "data/sales.csv in bundle.zip, first line 1",
    );
    expect(tableLocation({ sheet: "Jan", archive_member: "inner.zip!/books/q1.xlsx", file: "all.7z" })).toBe(
      "books/q1.xlsx in inner.zip in all.7z, Sheet Jan",
    );
    expect(tableLocation({ archive_member: "sales.csv" })).toBe("sales.csv");
    expect(tableLocation({ page: 4, table: 2, last_page: 5 })).toBe("page 4, table 2, last page 5");
    expect(tableLocation({ content: "text" })).toBe("the text of the document");
    expect(tableLocation({ file: "bill.jpg", content: "fields" })).toBe("bill.jpg, invoice or receipt fields found in the text");
    expect(tableLocation({ content: "messages", file: "invoice.eml" })).toBe("invoice.eml, the messages' headers");
    expect(
      tableLocation({ archive_member: "extract/CUSTOMERS.DAT", layout: "CUSTOMER-REC", record_length: 18, records: "rdw", code_page: "cp037" }),
    ).toBe("extract/CUSTOMERS.DAT, layout CUSTOMER-REC, 18-byte layout, variable-length records (RDW), code page cp037");
    expect(tableLocation({ records: "lines" })).toBe("one record per line");
    expect(tableLocation({ records: "other" })).toBe("records other");
    expect(tableLocation({ path: "VCALENDAR/VEVENT", parent: "calendars", archive_member: "fwd.eml!/a.ics", file: "in.eml" })).toBe(
      "a.ics in fwd.eml in in.eml, path VCALENDAR/VEVENT, child table of calendars",
    );
    expect(rowLocation("page=4,table=2,row=3")).toBe("Page 4, table 2, row 3");
    expect(memberLocation("a.tar!/b.zip!/c.csv")).toBe("c.csv in b.zip in a.tar");
    // As Postgres returns them (jsonb orders keys by length): the file first, then from the outside in.
    expect(tableLocation({ file: "members.xlsx", range: "A1:H34", sheet: "Koramangala", header_rows: 2 })).toBe(
      "members.xlsx, Sheet Koramangala, cells A1:H34, header rows 2",
    );
    expect(tableLocation({ file: "erp.sql", table: "orders", schema: "sales", database: "erp" })).toBe(
      "erp.sql, database erp, schema sales, table orders",
    );
    expect(tableLocation({ file: "r.zip", page: 1, table: 2, archive_member: "q/report.pdf" })).toBe(
      "q/report.pdf in r.zip, page 1, table 2",
    );
    expect(tableLocation({})).toBeUndefined();
    expect(tableLocation(null)).toBeUndefined();
  });
});

describe("grid windowing", () => {
  it("renders only the rows in view plus overscan", () => {
    expect(windowRange({ scrollTop: 0, height: 320, rowHeight: 32, count: 1000, overscan: 5 })).toEqual({
      start: 0, end: 16, before: 0, after: 984 * 32,
    });
    const middle = windowRange({ scrollTop: 32 * 500, height: 320, rowHeight: 32, count: 1000, overscan: 5 });
    expect(middle).toEqual({ start: 495, end: 516, before: 495 * 32, after: 484 * 32 });
    const bottom = windowRange({ scrollTop: 32 * 2000, height: 320, rowHeight: 32, count: 1000 });
    expect([bottom.end, bottom.after]).toEqual([1000, 0]);
    expect(windowRange({ scrollTop: -50, height: 64, rowHeight: 32, count: 3, overscan: 0 })).toEqual({ start: 0, end: 3, before: 0, after: 0 });
    expect(windowRange({ scrollTop: 0, height: 320, rowHeight: 32, count: 0 })).toEqual({ start: 0, end: 0, before: 0, after: 0 });
  });

  it("asks for more rows near the end of what is loaded", () => {
    const range = windowRange({ scrollTop: 0, height: 320, rowHeight: 32, count: 60, overscan: 0 });
    expect(nearEnd(range, 60)).toBe(true);
    expect(nearEnd(range, 500)).toBe(false);
  });
});

// Refusal reasons control-api records on an inbound address (control_api.inbound; unknown-recipient never is).
const MAIL_REASONS = [
  "address-disabled", "org-not-active", "consent-required", "malware", "message-too-large", "sender-not-verified", "sender-not-allowed",
  "too-many-messages",
];

describe("e-mail-in labels", () => {
  it("explains every refusal control-api can record, and something for a new one", () => {
    expect(Object.keys(MAIL_REFUSALS).sort()).toEqual([...MAIL_REASONS].sort());
    expect(mailRefusal("sender-not-allowed")).toMatch(/not a member/);
    expect(mailRefusal("brand-new-reason")).toBe("The message was refused.");
    expect(mailRefusal(null)).toBeUndefined();
  });

  it("labels files that arrived by e-mail or SFTP, not browser uploads", () => {
    expect(channelLabel("email")).toBe("Sent by e-mail");
    expect(channelLabel("sftp")).toBe("Sent by SFTP");
    expect(channelLabel("upload")).toBeUndefined();
    expect(channelLabel(undefined)).toBeUndefined();
  });
});
