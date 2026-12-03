# ADR-0019: Delimited parsing rules and the parse-time quarantine table
- Status: Accepted (P1-T4a)
- Date: 2026-12-04
- Spec references: §2 P1 ("unknown in, known out"), P12 ("fail visible: every rejected record goes to quarantine
  with a reason"), §5.7 (Delimited row), §15 P1 tests (golden corpus, CSV dialect and encoding fuzzing, header
  detection ≥ 95 %); plan D8 (Bronze keeps values as received); ADR-0013 (parse sandbox)

## Context
Delimited files are the most common upload and the least specified format: no declared encoding, delimiter, quote
character or header, and real exports add title rows, trailing empty fields and rows of the wrong length. A parser
has to make these calls from the bytes alone, and P12 forbids dropping what it cannot place.

## Decision
### 1. Every decision comes from the start of the file; the file is read once
The first MiB decides the encoding and the dialect, and the first 200 records decide the layout. The rest streams
through the same rules with constant memory (`parse_worker/formats/delimited.py`).

### 2. Encoding
- The sniff's hint (byte-order mark, UTF-16 byte pattern) wins. Next comes strict UTF-8. Otherwise charset-normalizer
  chooses, but only among code pages business exports use (Windows-125x, ISO-8859-1/2/15, KOI8, Shift-JIS/cp932,
  EUC-JP, GB18030, Big5, cp949/EUC-KR, DOS 437/850/866, Mac Roman).
- Short samples fit several code pages equally well (charset-normalizer reads short Windows-1252 text as Mac Latin-2
  with the same score). Among the near-ties, the reading that looks least broken wins. "Broken" means control
  characters, symbols glued to words, capitals inside words, or letters of unrelated scripts side by side. Next, a
  clean multi-byte decoding beats a single-byte one. Last, the more common code page wins.
- Bytes further on that the chosen codec cannot decode become U+FFFD and are counted in a warning. They do not fail
  the file.

### 3. Dialect and layout
- Candidate delimiters are `,` `;` tab `|`, and candidate quotes are `"` and `'`.
  - A dialect that splits at least half the records into several fields beats one that does not.
  - Next, the share of records with the most common field count decides.
  - Ties go to the extension's delimiter.
- Leading records with fewer than half their fields filled are a preamble: titles and "generated on" notes.
- The next record is the header when its cells read differently from the values below them. Cell kinds are text,
  number, year, date, e-mail, code and yes/no.
  - Text above text is no evidence. With no evidence either way, the record is a header unless it holds values.
  - A table of plain text without a header is therefore read with one. This is a known, tested limitation.
  - The labelled header set in the tests must stay at or above 95 % accuracy.
- Without a header the columns are numbered and the first record stays data.

### 4. Ragged rows, and the quarantine table
- Empty fields past the table's width are dropped (spreadsheet exports add them).
- Short rows are padded with nulls and kept. Padding is the only place a null appears.
- Rows that still have too many fields, and preamble records, go to a second dataset of the same file,
  **`quarantined rows`**. Its columns are `reason`, `field_count` and `fields`, the fields as a JSON array. Each row
  carries its line locator. The table's locator says `quarantine_of: data`.
- Blank lines and records whose fields are all empty hold no values. They are skipped and counted.
- Every count becomes a warning on the table, and from there reaches the manifest and the run page.

The quarantine is an ordinary Bronze dataset, registered with the batch. It is immutable and traceable to its lines
like any other, and the parser needs no new storage or contract. Later parsers (spreadsheets, documents) put rows
they cannot place in the same kind of table.

### 5. Warnings may grow while rows stream
Counts are known only at the end of a table. A parser may append to `TableMeta.warnings` until its last batch is
consumed, and the Bronze writer reads them after that batch.

### 6. Limits
- A field may be at most 8 Mi characters, so an unbalanced quote cannot swallow the file (`CORRUPT_FILE`).
- A table may have at most 16,384 columns (`TOO_MANY_COLUMNS`).
- Text in no supported encoding is refused with `UNKNOWN_ENCODING`.
- Error details carry line numbers and limits, never values.

## Consequences
- A CSV now routes to `delimited` instead of `UNSUPPORTED_FORMAT`. Plain `.txt` files and text files without an
  extension also parse, as one table, because no other parser claims them yet.
- The table is named `data`. The file name stays in the manifest's `source_locator.file`, so the sandbox protocol
  is unchanged.
- Floor 2 profiling (P1-T11b) and the data-quality engine (P7) see quarantined rows as a dataset. Review items for
  them come with the profile.
- Golden snapshots (`services/parse_worker/tests/corpus/delimited/*.json`) pin the behaviour. A change that alters
  output for the same bytes must bump the parser version.
