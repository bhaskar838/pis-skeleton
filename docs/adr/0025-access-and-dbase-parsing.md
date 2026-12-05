# ADR-0025: MS Access and dBase/FoxPro parsing
- Status: Accepted (P1-T6a)
- Date: 2026-12-05
- Spec references: §5.7 (format registry: MS Access `.mdb .accdb` via `mdbtools` (mdb-tables, mdb-export), N tables;
  dBase / FoxPro / Clipper `.dbf (+ .fpt/.cdx memo)` via `dbfread` with codepage detection, 1 table each), §4.1
  (stack: `dbfread`, `mdbtools` (CLI)), §8 (sandboxed parsers), §15 P1 demo (`old_billing.mdb`), §17 persona C (MS
  Access `.mdb`, FoxPro `.dbf`, Hindi party names); plan D2 (parse sandbox), D8 (Bronze keeps text as received);
  ADR-0013, ADR-0019, ADR-0023, ADR-0024

## Context
Small Indian businesses still keep books in desktop software built on MS Access (Jet/ACE) and on dBase-family tables
(FoxPro, Clipper, old dBase). Both are binary formats with no maintained pure-Python reader:
- **Access:** mdbtools, the only open reader, is a C library with command-line programs.
- **dBase:** dbfread reads the format, but not safely enough for hostile files. It reads a dBase III memo by
  scanning to the end of the file, and it builds that memo quadratically. It trusts the header's field list and
  record size. Its null and varchar handling for Visual FoxPro is partial.

A dBase table's long text (memo fields) lives in a second file beside it (`SALES.FPT` or `SALES.DBT` for
`SALES.DBF`). A file pipeline that takes one file at a time cannot read those values.

## Decision
### 1. Access: mdbtools programs, inside the sandbox (`access/1`)
- **Programs only.** The parser runs `mdb-tables`, `mdb-schema` and `mdb-export` as child processes of the sandbox
  job, so they inherit its address-space, CPU and file-size limits (ADR-0013). Nothing links the mdbtools library.
  Its programs are GPL and its library is LGPL; running them as separate programs keeps the platform's own code
  outside both licences.
- **Environment.** The programs get only `PATH` and `LC_ALL=C.UTF-8`. With `LC_ALL=C`, glib refuses non-ASCII table
  names. Their error output goes to `/dev/null`, because it can quote the file.
- **Tables.** `mdb-tables -1` lists the user tables in the database's order. System tables, saved queries and
  linked tables are not listed.
  - No tables: `NO_TABLES_FOUND`.
  - More than 1,000: `STRUCTURE_TOO_COMPLEX`.
  - A listed table with no schema is left out, and the first dataset gets the warning "N tables could not be read
    and are not included".
- **Schema.** `mdb-schema` with the access backend gives bracketed DDL. Indexes, relations, defaults and comments
  are turned off. Access forbids `[`, `]` and control characters in names, so the brackets cannot be faked. Column
  order and declared types (`Text (100)`, `Currency`) come from it, and the declared types go to Bronze as metadata.
  The table list and schema output are capped at 64 MiB (`STRUCTURE_TOO_COMPLEX`).
- **Rows.** The parser runs:

  ```
  mdb-export -H -b hex -0 <marker> -D %Y-%m-%d -T %Y-%m-%dT%H:%M:%S -- <file> <table>
  ```

  The CSV is read with a strict reader as the program writes it, in batches of up to 2 M cells (at most 65,536 rows).
  Locators are `row=17`, because Access has no row IDs.
- **Nulls.** Python 3.12's csv reader ignores `QUOTE_NOTNULL`, so a quoted empty string and a missing value would
  look the same. `-0` writes a marker (`\x01DCS-NULL\x02`) for nulls instead, which no Access text value contains.
  mdbtools itself writes empty text values as nulls, so the two cannot be told apart.
- **Values** (D8): numbers as stored (currency keeps four decimals, `1234.5600`), dates and times as ISO 8601 (Access
  has one type for both), yes/no as `true`/`false`, binary and OLE values as `base64:`, and replication IDs as
  `{6F9619FF-8B86-D011-B42D-00C04FC964FF}`. mdbtools 1.0 prints GUIDs with their last hyphen missing; the parser puts
  it back.
- **Failures.**
  - A file mdbtools cannot open, a password-protected `.accdb` (encrypted pages) included: `CORRUPT_FILE`, with a
    detail that says it may be damaged or protected.
  - A table whose export fails, whose CSV is malformed, or whose row width does not match its schema:
    `CORRUPT_FILE`.
  - mdbtools not installed: an error that says so. The image and CI install it.

### 2. dBase, FoxPro, Clipper: dbfread's layouts, our own bounded reader (`dbf/1`)
**Deviation from spec §4.1.** dbfread is used for its header and field-descriptor structures (`DBFHeader`,
`DBFField`) and its language-driver table (`codepages`). Records and memos are read by `formats/dbf.py`:
- **Header checks.** The field list must end inside the header and fit the record size. Fixed-size types must have
  their size. A table needs at least one field, and at most 16,384 (`TOO_MANY_COLUMNS`). Anything else is
  `CORRUPT_FILE`.
- **Records.** Reading stops at the header's record count, at the end mark, or at a short record. Deleted (`*`) and
  unknown-marker records are left out and counted. Locators are `record=17`: the `RECNO()` users see, with deleted
  records counted.
- **Memos** are read one block chain at a time, each capped at 64 MiB:
  - **FPT** (FoxPro): the block size is big-endian at offset 6, where 0 means 1-byte blocks; type 1 is text,
    others are pictures or objects (`base64:`).
  - **dBase III DBT:** 512-byte blocks; the text runs to `0x1A`.
  - **dBase IV DBT:** each block starts `FF FF 08 00`, followed by a little-endian length that includes the 8-byte
    head. The block size is at offset 20 for versions 0x8B, 0x8E and 0xCB.

  The memo kind comes from the companion's suffix, or else from the table's version byte. A missing memo file, an
  unreadable block or one over the cap gives a null and a counted warning. The missing-file warning tells the user
  to upload the table and its memo file together in one zip.
- **Visual FoxPro.** The hidden `_NullFlags` column (system flag 0x01) holds one bit per field, in field order and
  least-significant bit first: a varlength bit for each `V`/`Q` field, then a null bit for each nullable field
  (flag 0x02). This follows Microsoft's table-structure reference. A varchar or varbinary marked short keeps its
  length in its last byte. Integer, currency (four decimals), datetime (Julian day plus milliseconds) and double
  (shortest exact form) are decoded.
- **Code page.**
  - The header's language driver names it, looked up in dbfread's table.
  - If it is 0 (usual for Clipper and old dBase), the delimited parser's detection (ADR-0019) runs over a sample:
    field names, character values and the first 4 KiB of each text memo, up to 10,000 records or 1 MiB. Each value
    is whole and no memo is cut inside a character.
  - The guess is reported in a warning. Bytes the code page cannot decode are replaced and counted.
- **dBase 7** (version 0x04, or 0x8C with a memo) has 48-byte field descriptors and big-endian, sign-flipped numbers.
  It is refused as `UNSUPPORTED_FORMAT`, which opens a concierge case (P1-T8b), rather than read with the wrong
  layout.
- **Values** (D8): text as written. Numbers keep their digits; an overflow (`***`) is null and counted. Dates are ISO
  8601; one that is not valid is kept as written and counted. Logicals are `true`/`false`; `?` is null. A field type
  no reader documents keeps its bytes as `base64:`.

### 3. A table and its memo file travel together
- **Archives pair them** (`archives.pair_companions`, after the whole tree is expanded and scanned). A memo
  (`.fpt`, `.dbt`) or index (`.cdx`, `.idx`, `.mdx`, `.ndx`, `.ntx`) member waits until pairing. It is paired with
  the dBase table that has the same stem (case-folded), in the same folder of the same archive.
  - The memo goes to the sandbox with its table.
  - An index has nothing to read.
  - Both become the table's `companion` members. The parse report's member entry gains `companion_of` (the
    table's `n`).
  - Companions are not unsupported files, and `nothing_found` does not count them.
  - A memo or index with no table is quarantined as `UNSUPPORTED_FORMAT`, like any file no parser reads.
- **Sandbox protocol.** A `parse` request may carry `"memo": {"kind": "fpt" | "dbt", "size": M}`. The memo's M bytes
  follow the file's bytes on the same connection. The server checks the kind and the size. It writes the memo
  itself as `memo.fpt` or `memo.dbt` in the job directory; no name from the upload is used. The job hands it to the
  parser as `ParseSource.memo`. A memo of the wrong size fails the job, not the sandbox.
- **A lone `.dbf` upload** has no memo. Its memo values are null, and the warning says how to send both.

### 4. Fixtures and tests
- **Access fixtures** (`tests/corpus/access/`) are written by Jackcess 4.0.5 (Apache-2.0) in a Maven container
  (`scripts/corpus/access/`). The same tables are written as Jet 4 `.mdb` and ACE `.accdb`: 14 column types, nulls,
  quotes and CRLF in text, Hindi table and column names, an empty table, plus a database with no tables. The golden
  snapshots were taken with mdbtools 1.0.0, and both formats give identical output.
- **dBase fixtures** (`tests/corpus/dbf/`) are written byte by byte (`scripts/corpus/dbf/build.py`, `testing.make_dbf`,
  `make_fpt`, `make_dbt`).
- **mdbtools stand-ins.** Unit tests replace the programs with small Python scripts, so the parser's handling of
  every failure runs on any machine. The real-file tests skip where mdbtools is missing.
- **Linux runs.** `scripts/linux_pytest.sh` runs pytest in a Debian container with mdbtools and bsdtar, for
  developers on Windows or macOS.

## Consequences
- **Image:** `mdbtools` (Debian bookworm, 1.0.0) is added to the Python runtime image beside `libarchive-tools`.
  **CI:** the Python unit and integration jobs install `mdbtools` and `libarchive-tools`.
- **Dependency:** `dbfread>=2.0.7` (MIT) in parse-worker.
- **Web:** the parser labels "Microsoft Access" and "dBase / FoxPro".
- **Routing:** `mdb`, `accdb` and `dbf` were already sniffed (P1-T2b); the two parsers claim them at 0.9.
- **Not done, and why:**
  - **Access relationships and saved queries** are not datasets. They describe the data; they are not data. Staff
    can see them in the file if a mapping needs them.
  - **Encrypted Access files** are found only when mdbtools fails, so their reason is `CORRUPT_FILE`, not
    `ENCRYPTED_FILE`. Sniffing the Jet/ACE encryption flags would give the right reason.
  - **The Visual FoxPro null-bit order** follows Microsoft's reference. It has not been checked against a table
    written by Visual FoxPro itself; the fixtures are written by our own code.
  - **dBase 7 tables** are refused (§2).
  - **The null marker** can go once the platform runs Python 3.13, whose csv reader honours `QUOTE_NOTNULL`.
  - **Access attachment and multi-value fields** (ACE complex columns) have not been tried. They come out as
    whatever mdbtools prints.
  - **A table and its memo uploaded as two separate files** are not joined. Only an archive brings them together.
- **Later use (P1-T7d):** the same pairing and memo transport carry a fixed-width file's COBOL copybook
  (`CUSTOMERS.CPY` beside `CUSTOMERS.DAT`, memo kind `cpy`); see ADR-0033.
