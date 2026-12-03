# ADR-0020: Spreadsheet parsing: islands, header rows, merged cells and formulas
- Status: Accepted (P1-T4b)
- Date: 2026-12-04
- Spec references: §2 P1 ("unknown in, known out"), P12 ("fail visible"), §5.7 (Spreadsheet row: calamine +
  openpyxl, merged cells, formulas, multi-table islands, multi-row headers, hidden sheets), §15 P1 tests (golden
  corpus); plan D8 (Bronze keeps values as received); ADR-0013 (parse sandbox); ADR-0019 (layout rules and the
  parse-time quarantine)

## Context
A workbook is not a table. One sheet can hold several tables side by side, a title above them, notes below them,
a header spread over two rows with merged group labels, and formulas whose results were saved by Excel (or were
not, when another program wrote the file). Hidden sheets often hold the lookup tables the visible ones depend on.
The parser has to find the tables, keep every cell it cannot place (P12), and say what it decided.

## Decision
### 1. Libraries
- **python-calamine** (Rust, MIT) reads values from every format: `.xlsx` `.xlsm` `.xlsb` `.xls` `.ods`. It is fast
  and reads no macros, external links or embedded objects.
- calamine gives a formula's saved result but not the formula, and turns error results (`#DIV/0!`) into empty
  cells. For OOXML workbooks `formats/ooxml.py` adds both. It streams each worksheet part once through
  **defusedxml** with DTDs forbidden, and expands shared formulas with **openpyxl**'s translator (MIT), as Excel
  shows them. Worksheets whose XML holds no formula and no error are skipped after a byte scan.
- Formula text and error values are therefore known for `.xlsx`/`.xlsm` only. In `.xls`, `.xlsb` and `.ods` an
  error cell is empty and formulas are not listed.
- `.numbers` (Apple Numbers) is not read: no library in the stack supports it. It stays `UNSUPPORTED_FORMAT`,
  for the concierge case stub (P1-T8b) to pick up (P1-Q6).

### 2. Tables are islands
Every worksheet is read in workbook order, hidden ones too. Chart and dialog sheets are skipped.
- **Occupancy.** A cell is filled when it holds a value. Whitespace is not a value. A merged range counts as filled
  when its first cell is.
- **Islands.** Blank rows and blank columns separate tables. The used area is cut again and again along fully blank
  rows and columns (XY-cut) until no blank line crosses a block. Blocks are taken in reading order: top to bottom,
  then left to right.
- A block of one row is not a table, nor is a block whose first 20 rows are all titles or notes. Its cells go to
  **`cells outside tables`** (columns `sheet`, `cell`, `value`, `reason`). That dataset is the spreadsheet
  counterpart of the delimited parser's quarantine table: titles, notes, a lone total. Each row's locator names the
  cell.

### 3. Layout of each table
The rules are those of ADR-0019, shared in `formats/layout.py`. Cell kinds come from typed values: a float is a
number, or a year when it is a whole number from 1900 to 2099; a date or duration is a date; text is classified as
in delimited files.
- **Preamble.** Leading rows with fewer than half their cells filled, or with a single value, are a title or a note.
  A title merged across the table fills the row but is still one value. These rows go to `cells outside tables`
  with reason `preamble`.
- **Header.** The next row is the header when it reads differently from the values below it.
- **More header rows**, at most three in all. A row below the header is another header row when all of the
  following hold:
  - it holds only header-like cells (text, codes, years);
  - the row above groups it, either with a merged range (across columns, or reaching down into this row), or with a
    label written once and followed by blanks ("Q1", blank, blank above "Jan Feb Mar");
  - with a merged range, the rows below do not contradict it. With a label written once, the row must also read
    clearly differently from the rows below it.

  A sparse row just above the header is a group row, not a title, when its first column is blank and each of its
  labels stands above a named column. Titles almost always start in column A.
- **Names.** Header rows flatten to `Parent / Child` (`Q1 / Jan`). A label written once covers the blank cells to
  its right. A name merged down over two rows appears once.
- **No header.** Without a header the columns are numbered, with a warning.

### 4. Values as received (plan D8)
- Whole numbers lose `.0` below 2^53. Other numbers use the shortest exact form.
- Booleans are `true` and `false`.
- Dates and date-times are ISO 8601.
- Durations are ISO 8601 (`PT36H`, `PT1H30M`). calamine returns ODS durations under a day as times of day
  (`00:45:00`) and longer ones as the file's own text (`PT36H00M00S`); both are kept as given.
- Errors are written as Excel shows them, where known (§1).
- Every cell a merged range covers repeats the range's value, which is what the sheet shows. A warning counts the
  merged ranges in a table's rows. Merges in the header only shape the column names.
- Formulas have their own dataset, **`formulas`** (`sheet`, `cell`, `formula`), in sheet order. Formulas without a
  saved result are counted in a warning, because those cells are empty in the tables.

### 5. Datasets and locators
- One dataset per table, named after its sheet: `Sales`, then `Sales (2)` for a second table on the same sheet.
  The locator is `{"sheet", "range", "header_rows"}`, plus `visibility: hidden | very_hidden`. Rows carry
  `sheet=Sales!A5:F5`.
- Hidden sheets are read, flagged and warned about. Workbooks with macros get a warning that the macros were not
  run.
- `cells outside tables` and `formulas` follow the tables when they have rows.

### 6. Limits and cost
- calamine holds a sheet densely in memory: about 35 bytes a cell plus its text. A sheet spanning more than
  **20 million cells** (rows from the top × used columns) is refused with `SHEET_TOO_LARGE`. That is what fits the
  sandbox's 1.5 GB job limit.
- calamine loads a sheet before its size is known. A sheet too large for memory therefore ends at the job's memory
  limit and is quarantined as `PARSE_FAILED`. The sandbox exists for such files (ADR-0013).
- Throughput on the development machine is about 11 s for a 100,000 × 20 sheet: 3.5 s in calamine and ~3.7 µs a
  cell in Python. At the 20-million-cell limit that is about two minutes, well inside the one-hour job timeout.
- Unreadable workbooks are `CORRUPT_FILE`, and password-protected ones `ENCRYPTED_FILE`. Details name the exception
  type, never a value.

## Consequences
- `.xlsx`, `.xlsm`, `.xlsb`, `.xls` and `.ods` route to `spreadsheet` instead of `UNSUPPORTED_FORMAT`.
- A plain-text table without a header is still read with one (ADR-0019). The same holds for a table with a
  two-row text header written without merges: its second row stays data unless the rows below differ in kind.
- The corpus (`services/parse_worker/tests/corpus/spreadsheet/`) has `.xlsx`, `.ods` and `.xls` files. They are
  built with openpyxl, patched with the saved results and shared formulas Excel writes, and with minimal BIFF8 and
  OpenDocument writers in `parse_worker.testing`. There is no `.xlsb` file: no writer is available, and calamine's
  own tests cover the format.
- Golden snapshots pin the behaviour. A change that alters output for the same bytes must bump the parser version.
- New reason code `SHEET_TOO_LARGE`. The upload pages (P1-T12a) need a label for it.
