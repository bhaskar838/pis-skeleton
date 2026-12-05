# ADR-0026: Tally and QuickBooks IIF exports
- Status: Accepted (P1-T6b)
- Date: 2026-12-05
- Spec references: §5.7 (format registry, "Accounting exports": Tally XML/JSON exports, QuickBooks `.iif`, `.qbo`;
  dedicated parsers mapping vouchers, ledgers, stock items, parties; N tables), §17 persona C (Tally books, Hindi
  party names), §5.9 (Bridge connector `tally`, Phase 5); plan D8 (Bronze keeps text as received);
  ADR-0019, ADR-0022 (the structured parser's row engine), ADR-0023

## Context
Most small Indian businesses keep their books in Tally. Tally exports a company's masters and vouchers in two
formats with one object model:
- **XML.** Tally.ERP 9 and TallyPrime both write it. TallyPrime writes UTF-16 LE with a byte-order mark by default.
- **JSON ("JSONEX").** TallyPrime 4 and later write it.

The generic structured parser (ADR-0022) has read both since P1-T4c, but that is not enough:
- Its tables follow the envelope (`ENVELOPE/BODY/IMPORTDATA/REQUESTDATA/TALLYMESSAGE/VOUCHER`).
- XML and JSON give different tables and columns, so a mapping template written for one export does not read the
  other.
- Tally's quirks get in the way:
  - Tally writes "not applicable" as the control character U+0004 (`&#4; Primary`). XML 1.0 forbids that
    character, so a conforming parser rejects the whole file.
  - Every field of an object is written, even when it is empty.
  - A voucher's ledger lines are `ALLLEDGERENTRIES` or `LEDGERENTRIES`, depending on the voucher's view.
  - A list of plain values (`ADDRESS.LIST`) and a list of records (`BILLALLOCATIONS.LIST`) look the same.

QuickBooks Desktop exports and imports IIF: tab-separated text in blocks. `!` header lines name a record type's
fields, and a transaction is a `TRNS` line, its `SPL` (split) lines and `ENDTRNS`. QuickBooks writes IIF in the
Windows code page. A `.qbo` file (Web Connect) is a bank download in OFX, not a QuickBooks export.

## Decision
### 1. Tally: one object model for XML and JSON (`tally/1`)
- **Objects.**
  - XML: each child of a `TALLYMESSAGE` element (`COLLECTION` in an HTTP export) is an object.
  - JSON: each item of a `tallymessage` array, at any depth, is an object.
  - An object's kind is its tag (XML) or `metadata.type` (JSON), lowercased.
- **Tables.** One per kind: `vouchers`, `ledgers`, `groups`, `stock items`, `units`, `godowns`, `cost centres`,
  `currencies`, `voucher types`, `companies`, …. Another kind is named after its tag. A JSON object whose metadata
  names no type goes to `objects`.
- **Child tables.**
  - A list of records is a child table named after the list: `vouchers / ledger entries`,
    `vouchers / inventory entries / batch allocations`, `ledgers / names` (`LANGUAGENAME.LIST`).
  - Its rows start with `_parent_row`, as in ADR-0022.
  - The two names for one list (`allledgerentries` and `ledgerentries`, `allinventoryentries` and
    `inventoryentries`) share one table. Its `_list` column keeps the name the file used.
  - A list item that holds only lists has no row, because a table without columns is not handed out and its
    children would lose their parent. Its lists hang from the row above it (`companies / zone / tax`).
- **Columns.** Tally's field names in lowercase, without `.list`. They are the same for both formats, so one
  mapping template reads either.
  - **Attributes.** An object's attributes (XML) or `metadata` keys (JSON) become `@vchtype`, `@remoteid`, …. The
    JSON `metadata.type` is left out, because it names the table.
  - **Nested fields.** A field's attribute becomes `gstregistration.taxtype`. A field with fields inside it is
    flattened to `field.inner`, and its own `value` is the column `field`.
  - **Value lists** (`ADDRESS.LIST`, the names and aliases in `NAME.LIST`, a user-defined field) are one column,
    one value per line. Their type declarations (`TYPE="String"`, JSON's `{"metadata": true, "type": …}` header)
    are not data and are left out. A field repeated in one record also keeps every value, one per line.
  - **User-defined fields** are `udf:name` in both formats: XML's `TallyUDF` namespace, JSON's `udf:` keys.
  - **Empty fields** (empty or blank) are left out, so a column exists only where some row has a value. Empty
    objects and list items have no row, but they still count in the `object=` numbering.
- **Values** as received (D8): `20240401`, `-11800.00`, ` 200 Kg`, `50.00/Kg`. Yes/no is kept as each format writes
  it: `Yes`/`No` in XML, `true`/`false` in JSON. JSON numbers keep their written digits. U+0004 stays in the value
  (`"\u0004 Primary"`).
- **Company.** The export's company (`SVCURRENTCOMPANY`, JSON `static_variables` `svCurrentCompany`) is added to
  every table's locator as `company`.
- **Row locators:** `object=12` (the twelfth object in the file) and, in child tables,
  `object=12,path=ledgerentries[2]/billallocations[1]` (1-based, in file order, with the list name the file used).

### 2. Tally XML reading
- **Encoding.**
  - A byte-order mark decides. Otherwise the declared encoding decides; an unknown one is `UNKNOWN_ENCODING`. A
    declared UTF-16 or UTF-32 without a mark is ignored, because the bytes say otherwise.
  - Otherwise the encoding is UTF-8 or the most likely code page, detected as for delimited text.
  - Undecodable bytes become U+FFFD and are counted in a warning.
- **Control characters.** Before the XML parser sees the text, a shield maps C0 control characters (other than tab,
  LF and CR) to private-use code points behind an escape character (U+F8F0, doubled when it occurs itself). Raw
  characters and character references (`&#4;`, `&#x4;`) are both mapped. Values are restored afterwards.
  - NUL, U+FFFE and U+FFFF become U+FFFD; no text column can hold NUL.
  - The shield works across read boundaries: a partial reference at the end of a read waits for the next read.
- **Streaming.** defusedxml `iterparse`. Each object is emitted when its end tag is read, and its elements are
  freed, so one object is in memory at a time.
- **Refusals.**
  - Entity declarations and external references: `UNSAFE_XML`.
  - Broken XML: `CORRUPT_FILE` ("not well-formed XML at line L, column C").

### 3. Tally JSON reading
- `ijson` events with floats off. An object builder starts at each `tallymessage` item and is emitted when the item
  closes.
- The encoding is the sniffed one: UTF-8 with or without a byte-order mark, or UTF-16 or UTF-32 by their mark.
- Broken or cut-off JSON: `CORRUPT_FILE`.
- **Limits** (both formats): nesting depth 64, 1,000,000 elements or values in one object (`STRUCTURE_TOO_COMPLEX`),
  and ADR-0022's table and column limits. An export with no masters or vouchers is `NO_TABLES_FOUND`.

### 4. QuickBooks IIF (`quickbooks/1`)
- **Tables.** One per record type: `accounts` (ACCNT), `customers` (CUST), `vendors` (VEND), `items` (INVITEM),
  `employees`, `classes`, `transactions` (TRNS), `transaction splits` (SPL), `file header` (HDR), and the other
  types IIF names. Another type is named after itself, in lowercase. Record types are case-insensitive.
- **Headers.** A `!TYPE` line names the fields of the records after it. A later header for the same type replaces
  it, and columns are added as first seen. Field names lose one pair of surrounding quotes, and trailing empty names
  are dropped.
- **Columns.** The field names as written (`TRNSTYPE`, `DATE`, `ACCNT`, `AMOUNT`).
  - An empty name in the middle of a header becomes `_column_N`.
  - Values past the header's last field go to `_extra_1`, `_extra_2`, … and those lines are counted.
- **Splits.** Splits hang from their transaction. A `transaction splits` row's `_parent_row` is the `TRNS` row
  before it in the same block. `ENDTRNS` closes the block, and so does the next `TRNS`.
  - A split outside a block is kept, with a null parent, and counted.
- **Values** as received (D8): `7/1/2024`, `-1250.00`. A value loses one pair of surrounding quotes, and an empty
  value is null.
- **Nothing is dropped.** A record whose type has no header before it goes to `quarantined rows`, with its whole
  line in the column `line`, and it is counted.
- **Encoding.** The sniffed encoding, else UTF-8 or the detected Windows code page. A byte-order mark is not part of
  the first record type. Undecodable bytes become U+FFFD and are counted.
- **Refusals.**
  - A line longer than 1 MiB: `CORRUPT_FILE`.
  - A file with headers but no records: `NO_TABLES_FOUND`.
- **Row locators:** `line=17` (physical lines, blank lines counted).

### 5. Routing and the shared row engine
- **Sniffing.** `tally-json` is new: JSON whose first 8 KiB has a `"tallymessage"` key. `tally-xml` (an `ENVELOPE`
  with `TALLYMESSAGE` or `TALLYREQUEST`) and `iif` (a known `!` header on the first line) were already sniffed
  (P1-T2b).
- **Scores.**
  - `tally` claims `tally-xml` and `tally-json` at 0.9.
  - `quickbooks` claims `iif` at 0.9.
  - `structured` stays the fallback at 0.3 for both Tally formats (ADR-0022 §8). It reads a `tally-json` file as
    one document, even under a `.jsonl` name.
- **Shared row engine.** Both parsers write through ADR-0022's `Sink`: spill files, `_parent_row`, table and column
  limits, `quarantined rows` last. One fix there: in a linked child table, a row without a parent now has a null
  `_parent_row` instead of the text `None`. Only IIF orphan splits produce such rows.

### 6. Fixtures and tests
- `scripts/corpus/accounting/build.py` renders one description of a day book into two formats:
  - XML (UTF-16 LE with a byte-order mark and CRLF, as TallyPrime writes it);
  - JSONEX (UTF-8).
- The day book has:
  - a GST sales invoice with an inventory line, batch, accounting, category and cost-centre allocations, rate
    details, a bill reference, a UDF and a Hindi party name;
  - a receipt with a bank allocation;
  - a journal (XML only).
- The same script writes a masters export (groups, ledgers with Hindi names and aliases, a stock item, a unit) as
  ASCII XML with character references. It also writes an IIF book in cp1252.
- The fixtures follow Tally's published integration documentation (XML and JSON) and Intuit's IIF documentation.
- A test checks that the XML and JSON day books give the same tables, columns, locators and values.

## Consequences
- **No new dependency.** Both parsers use defusedxml and ijson, which are already in parse-worker.
- **Web:** the parser labels "Tally" and "QuickBooks IIF".
- **Parties are ledgers.** Tally keeps a party's details (mailing name, address, GSTIN, state) on its ledger master,
  under the Sundry Debtors or Sundry Creditors group. A voucher names the party in `partyledgername`. There is no
  separate parties table: picking parties out of `ledgers` by group is mapping work (Floor 2), not parsing.
  QuickBooks has `customers` and `vendors` tables of its own.
- **QBO** moves to the bank-statement parser (P1-T6c), because the file is OFX.
- **Not done, and why:**
  - **A character reference inside a CDATA section** is read as the character, not as literal text. The shield
    does not track CDATA, and Tally does not write CDATA.
  - **Tally `.900` data folders** are read through the Bridge only (SPEC §5.7).
  - **Report-format XML** (a report such as the Day Book exported as displayed) has no `TALLYMESSAGE`. It is
    sniffed as plain XML and read generically by `structured`.
  - **Busy and Marg export formats** have no public specification. Their Excel, CSV and XML exports go to the
    existing parsers; a dedicated parser waits for real samples.
  - **Exports from real installations.** The fixtures follow the vendors' documentation. They have not been checked
    against files written by TallyPrime or QuickBooks Desktop.
