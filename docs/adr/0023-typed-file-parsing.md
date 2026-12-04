# ADR-0023: Typed files: columnar, statistical and SQLite parsing
- Status: Accepted (P1-T4d)
- Date: 2026-12-04
- Spec references: §5.7 (Columnar / binary data: `.parquet .avro .orc .feather .arrow`, pyarrow / fastavro, 1+
  tables; Statistical: `.sav .sas7bdat .dta .xpt`, pyreadstat, 1 table + label dict; Embedded DB files: `.db .sqlite
  .sqlite3`, open read-only, every table becomes a dataset), §8 (malicious files), §15 P1 tests (golden corpus);
  plan D2 (parse sandbox), D8 (Bronze keeps values as received); ADR-0013, ADR-0019, ADR-0022

## Context
The earlier parsers read text: delimited files, spreadsheets, JSON/XML/YAML. The files in this task carry their
own types. A Parquet column is a `decimal128(12, 2)`, an SPSS variable is a double with the format `DATE11` and
value labels, and a SQLite column declares `INTEGER`. Bronze stores every value as text (D8), so two things matter:
- the text must be exact and consistent across formats;
- the declared types must not be lost, because Floor 2 should not have to read the file again to learn them.

These formats also nest (Parquet and Avro lists and structs), keep metadata beside the data (labels, the schema
of a database), and SQLite can embed code: views, triggers and generated columns.

## Decision
### 1. Shared rules
- **Text forms.** All three parsers follow `formats.base.as_text`, which this task tightens in two ways:
  - Whole floats are written as integers (`3`, not `3.0`). The spreadsheet parser already did this, and SPSS, Stata
    and SAS store every number as a double.
  - Durations are ISO 8601 (`PT1H30M`). The helper moved from the spreadsheet parser to `base`.
- **Declared types.** `TableMeta.source_types` holds the declared type of each column, and the Bronze writer stores
  them as the Parquet metadata key `dcs.source_types`:
  - Arrow types for columnar files (`decimal128(12, 2)`, `timestamp[ms, tz=UTC]`, `arrow.uuid`);
  - display formats for statistical files (`F8.2`, `%td`, `DATE9.`);
  - declared column types for SQLite (`INTEGER`, `VARCHAR(20)`).

  `_parent_row` and the metadata tables have none. Text formats leave the list empty, and nothing is written.
  Adding metadata does not change the Bronze version or the schema hash.

### 2. Columnar: Parquet, ORC, Arrow IPC / Feather, Avro (`columnar/1`)
- **Tables follow ADR-0022.**
  - Records are rows of `data`.
  - Structs flatten into dotted columns (`customer.address.city`).
  - Each variable-length list becomes a child table named by its column path (`lines`, `lines.taxes`), with
    `_parent_row` as the first column.
  - A list of plain values gives the column `value`, and a map gives `key` and `value`.
  - A fixed-size list (a vector, a coordinate) is one value, so it stays one cell as JSON.
  - Every list level is a table, even one with no columns of its own (the outer list of `list<list<int>>`). So
    `_parent_row` always points one level up, and the root table exists even when every column is a list.
- **Row locators** are `row=17` (the record, from 1), and `row=17,path=$.lines[2].taxes[0]` for child rows. Path
  positions count from 0, as in JSON. A name that needs quoting (`$['a, b'][0]`) makes the whole value JSON-quoted.
- **Values** are converted column by column in C (`pyarrow.compute`):
  - Floats are in shortest form, with `NaN`, `Infinity` and `-0` → `0`.
  - Decimals keep their scale. A negative scale is written out in full (`1E+3` → `1000`).
  - Timestamps are ISO with a `T` and the unit's fraction digits (`2026-04-01T09:30:15.250`). A zoned timestamp is
    written in its zone with `Z` or `+05:30`, and an unknown zone falls back to UTC.
  - Dates and times are ISO.
  - Durations and month-day-nano intervals are ISO 8601, exact to the nanosecond.
  - Binary is `base64:`, a UUID extension is its canonical text, and JSON extensions keep their JSON.
  - Dictionaries and run-end encoding are decoded.
  - Unions and anything else go to JSON per value.
- **Reading.** Each table is one pass over the file that reads only the top-level columns it needs:
  - Parquet uses `iter_batches(columns=…)`.
  - ORC reads stripe by stripe.
  - Arrow IPC reads batch by batch with `included_fields`, without memory mapping, because the job's address-space
    limit counts mapped files.
  - Feather v1 has no batches, so it is read whole. pyarrow deprecates the format, but such files still arrive.

  Child rows are numbered with running offsets per list level, so `_parent_row` equals the parent's
  `__dcs_row_number` across batches and row groups. Two tests check this: a Bronze round trip, and a Hypothesis
  comparison with a Python reference. Null lists, including ones whose offsets span values, add no rows.
- **Avro** has no columns. fastavro (MIT, with the snappy, zstd and lz4 codecs) decodes the records once into a
  temporary lz4 Arrow IPC file in the job directory, and the passes read that.
  - **Schema mapping.**
    - Logical types become Arrow types: decimal, date, time, timestamp (UTC or local; `-nanos` included) and
      duration. UUIDs and enums become text.
    - A union of null and one type is that type, and a union of several types is one text column.
    - A record that contains itself is written as JSON where it recurs.
    - A top-level value that is not a record gets the column `value`.
  - **Text decoding.** Strings that are not valid UTF-8 are decoded with replacement rather than failing the file.
- **Failures.**
  - Unreadable files give `CORRUPT_FILE`.
  - Encrypted Parquet columns give `ENCRYPTED_FILE`.
  - Features pyarrow lacks (an unknown codec) give `UNSUPPORTED_FORMAT`.
  - More than 64 nesting levels or 1,000 tables give `STRUCTURE_TOO_COMPLEX`, and more than 16,384 columns give
    `TOO_MANY_COLUMNS`.
  - A file without columns gives `NO_TABLES_FOUND`.

  Library messages are never forwarded; only the exception type is.

### 3. Statistical: SPSS, Stata, SAS, SAS transport (`statistical/1`)
- **ReadStat** (pyreadstat, Apache-2.0, numpy only; no pandas), with dict output and `user_missing=True`.
- **`data` table.** One row per case (`row=17`) and one column per variable, holding the values as stored: codes,
  not their labels.
  - Whole numbers are written as integers.
  - Variables with a date, time or datetime format are ISO 8601.
  - SPSS user-missing values (`99` = refused) stay values, and their declaration is listed in `variables`.
  - Stata and SAS special missing values are written as those packages show them (`.a`, `.A`, `._`).
  - An empty string is null, as an empty cell is elsewhere.
  - The table locator carries a SAS member name and a file label when present.
- **`variables` table.** One row per variable: name, label, storage type, display format, SPSS measure level,
  value-label set and declared missing values (`99`, `90 to 99`, `.a`).
  - SAS files name every variable's display format (`BEST12.`) where other files name a label set, so only sets
    the file actually holds are listed.
- **`value labels` table.** Variable, value, label (`gender`, `1`, `Male`), when the file has labels. This is the
  spec's "label dict" as a table Floor 2 can join.
  - A SAS data file keeps its labels in a separate catalog (`.sas7bcat`) that does not arrive with it, so a SAS
    file has no `value labels`.
- **Chunks.** Big files are read in chunks of about 4 M values (`row_offset`). A compressed file has to decode
  everything before a chunk's start, so long files cost more than linear time: about 0.8 µs per row skipped.
- **Encoding fallback.** A file whose declared encoding fails is read as Windows-1252, with a warning.

### 4. SQLite (`sqlite/1`)
- **Opening.** The file is opened with `mode=ro&immutable=1`: no journal, no WAL, no locks, and the file is never
  written. The connection then:
  - sets `trusted_schema=OFF`, so a function named in the schema runs only if SQLite marks it harmless;
  - sets `query_only`, `mmap_size=0` and `cell_size_check`;
  - installs an authorizer that allows SELECT, reading columns, functions, and only three pragmas: `table_list`,
    `table_xinfo`, and `data_version`, which FTS5 reads.

  Extension loading stays off. Writes, `ATTACH`, `writable_schema` and `load_extension` are refused, as the tests
  check.
- **Tables.**
  - Every ordinary and virtual table becomes a dataset, in creation order.
  - Views (queries, not data), `sqlite_*` tables and virtual-table shadow tables are not datasets.
  - A table that cannot be read at all is skipped and counted in a warning.
  - A generated column whose expression SQLite does not trust (an application's own function) is left out, with
    a warning.
  - The schema itself is the last dataset, `sqlite_schema` (type, name, table, SQL, `object=` locators), so
    foreign keys, indexes, views and triggers reach Floor 2 as data.
  - A database without tables gives `NO_TABLES_FOUND`.
- **Rows.** In rowid order with `rowid=7` locators. If `rowid`, `_rowid_` and `oid` are all real columns, rows
  come in table order with `row=N`. `WITHOUT ROWID` tables come in primary-key order and virtual tables in their
  own order, both with `row=N`.
- **Values.**
  - Integers are as stored and reals are in shortest form.
  - Text is as stored. Text that is not valid UTF-8 is replaced and counted.
  - Blobs are `base64:`.
  - The empty string is a value distinct from NULL here, and it stays one.
- **Failures.** Damage found while opening or reading gives `CORRUPT_FILE`, and the detail gives the row count
  reached. More than 1,000 tables gives `STRUCTURE_TOO_COMPLEX`.

### 5. Routing
| Format | Parser | Score |
|---|---|---|
| `parquet`, `orc`, `arrow`, `feather`, `avro` | `columnar/1` | 0.9 |
| `sav`, `dta`, `sas7bdat`, `xpt` | `statistical/1` | 0.9 |
| `sqlite` | `sqlite/1` | 0.9 |

Sniffing is unchanged. Feather v2 files are Arrow IPC files and sniff as `arrow`, so `feather` means version 1.

## Consequences
- Every format family of §5.7 except archives, mailboxes, documents and legacy databases (later Milestone B tasks)
  now reaches Bronze.
- **New parse-worker dependencies:**
  - `fastavro[codecs]` (MIT; with `cramjam`, `lz4` and `backports.zstd`);
  - `pyreadstat` (Apache-2.0; `numpy`, `narwhals`);
  - `numpy` (BSD-3-Clause), declared directly because the columnar parser numbers child rows with it.

  ORC timestamps need the IANA zone database, which the runtime image (`python:3.12-slim-bookworm`) ships. The
  Windows test run points `TZDIR` at the `tzdata` package.
- The web app labels the new parsers and shows `Row 3, path $.lines[0]`, `Row ID 7` and `Variable sex, value 1`.
- **Corpus:** `tests/corpus/columnar/`, `statistical/` and `sqlite/`.
  - Six statistical inputs come unchanged from pyreadstat's test data (Apache-2.0). `NOTICE.md` credits them.
  - The rest were generated for the corpus.
  - Snapshots now include `source_types` for typed formats only, so older snapshots are unchanged.
- **Not done, and why:**
  - **Arrow IPC stream files** (`.arrows`, no magic number) are not sniffed.
  - **SPSS portable files** (`.por`) are not routed.
  - **SAS catalogs** cannot be joined to a data file uploaded alone. Archive handling may pair them later.
  - **SPSS document notes** are not kept.
  - **Avro durations:** fastavro turns months into 30 days.
  - **Avro type names:** an Avro `uuid` or `enum` is recorded as the Arrow type it was read as.
  - **Half-precision floats** are written in their float32 shortest form (`0.099975586` for 0.1).
  - **Partitioned Parquet datasets** (many part files) arrive as archives and are each parsed as a file.
- Golden snapshots pin the behaviour. A change that alters output for the same bytes must bump the parser version.
