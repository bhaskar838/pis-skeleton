# ADR-0033: Fixed-width and mainframe files, read with their COBOL copybook
- Status: Accepted (P1-T7d)
- Date: 2026-12-06
- Spec references: §5.7 ("Fixed-width & mainframe | .dat .txt + COBOL copybook (.cpy), EBCDIC | User uploads the
  copybook → parser compiles a record layout → decodes EBCDIC (cp037/cp500) → packed decimal (COMP-3) support"; "never
  silently dropped"), §5.8 (Mainframe via the File channel), plan D8 (values as received); ADR-0013 (sandbox),
  ADR-0024 (archives), ADR-0025 (a dBase table's memo file)

## Context
Mainframe extracts and older banking or payroll systems write fixed-width files: no delimiters and no header, only
bytes at fixed positions. What the bytes mean is in a COBOL copybook: field names, positions and storage formats
(text, zoned decimal, packed decimal `COMP-3`, binary `COMP`). A file from z/OS is usually in EBCDIC, not ASCII.
Without its copybook such a file is a block of bytes: sniffing calls it `binary`, `ebcdic-text` or `text`, and no
parser can find columns in it.

The spec says the user uploads the copybook. An upload is one file, and Phase 1 has no per-source settings to keep a
copybook in, so the copybook needs a way to travel with its data.

## Decision
### 1. The copybook travels beside its data file, in an archive
- A `.cpy` file sniffs as `copybook` (already so in the sniffer). No parser claims it: on its own it is a companion,
  like a dBase memo file (ADR-0025).
- In an archive, a copybook pairs with every data file of **the same name in the same folder**: `CUSTOMERS.CPY` with
  `CUSTOMERS.DAT`, `customers.txt` or `CUSTOMERS` (case ignored).
  - A data file is a member that sniffs as `binary`, `ebcdic-text`, `text` or `log`. A text file that would have
    been read as delimited text is read with its copybook instead.
  - The copybook's member outcome is `companion`; `companion_of` names the first data file it pairs with.
  - A copybook with no data file is quarantined `UNSUPPORTED_FORMAT`, like a memo file with no table.
  - A data file with no copybook goes where it would have gone: delimited text, or `UNSUPPORTED_FORMAT`.
- The sandbox receives the copybook as the parse's memo file (`MEMO_KINDS` gains `cpy`), so `ParseSource.memo` is
  the copybook. It is read with the data file and never stored in Bronze.
- Pairing goes by name only. Guessing (the folder's only copybook with its only other file) could read a README with
  a payroll layout. A copybook kept for a source and applied to every later file is open question P1-Q8.

### 2. Parser `copybook/1` compiles the copybook itself
- The copybook is compiled by our own code (`formats/copybook.py`, standard library only). The Python copybook
  libraries either need a JVM (Cobrix), stop at the first clause they do not know, or turn values into floats.
- **Source.** Fixed format (sequence area in columns 1 to 6, indicator in column 7, code in 8 to 72, identification
  area after that) is recognised when every line fits it; otherwise the source is free format. Comment lines (`*`,
  `/`), debugging lines (`D`), `*>` comments and continuation lines (`-`) are handled.
- **Entries.** Levels 01 to 49 and 77. Level 66 (`RENAMES`) and 88 (condition names) hold no data and are skipped.
  The clauses read are `PICTURE`, `USAGE`, `OCCURS` (with `TO … DEPENDING ON`), `REDEFINES`, `SIGN LEADING/TRAILING
  [SEPARATE]` and the usages written alone (`COMP-3`). `VALUE`, `JUSTIFIED`, `BLANK WHEN ZERO`, `GLOBAL` and
  `EXTERNAL` change nothing in a file and are skipped. `SYNCHRONIZED` is read without slack bytes, with a warning.
  Statements that are not entries (`FD`, `COPY`, divisions) are counted in a warning.
- **Records.** Several 01 records describe one record area, as they do under one FD: each after the first is read
  as a `REDEFINES` of the first. A copybook that starts below 01 (`05 …`) is one record named `RECORD`.
- **Refused copybooks** quarantine the data file `CORRUPT_FILE`, with the line number and what is wrong (never the
  copybook's text): a group with a `PICTURE`, a `REDEFINES` of nothing earlier, a numeric item of more than 38
  digits, a binary item of more than 18, a usage that is not supported, and so on. Copybooks are capped at 1 MB
  (`STRUCTURE_TOO_COMPLEX`), records at 1 MB, `OCCURS` at 100,000, nesting at 49 levels.

### 3. Records: descriptor words, lines or fixed length
- **RDW.** Variable-length records with record descriptor words (a z/OS transfer with `RDW`): a 2-byte length that
  counts itself, then two zero bytes, before each record. Chosen when the first 1,000 descriptors (or all of them)
  chain exactly.
- **Lines.** When every item of the layout is DISPLAY (text or zoned) and the file has line breaks in its code page
  (LF or CR LF; NL or LF in EBCDIC). A UTF-8 byte order mark is not data.
- **Fixed length**, the layout's length, otherwise.
- **The code page.** EBCDIC when the copybook says so in a comment (`DCS-CODEPAGE: CP500`; `CP037`, `CP1140`), when
  the sniffer found EBCDIC text, or when the DISPLAY fields of the first records read better as EBCDIC than as ASCII.
  A layout with no DISPLAY item (all binary and packed) is EBCDIC. EBCDIC defaults to cp037. An ASCII file is UTF-8
  when its first 64 KB are, else Windows-1252. UTF-16 and UTF-32 files are refused (`UNSUPPORTED_FORMAT`).

### 4. Values, as received
- One table, named after the record, with one column per elementary item and occurrence. `FILLER` has no column.
  `OCCURS` gives `AMOUNT (1)`, `AMOUNT (2)` (and `AMOUNT (2, 3)` nested). A name used in two groups is qualified
  with its group (`HOME-ADDRESS.CITY`).
- Alphanumeric and edited items: their text, trailing spaces removed (edited items: leading ones too).
- Zoned decimal (sign overpunched, or `SEPARATE`), packed decimal (`COMP-3`; `COMP-6` unsigned) and binary (`COMP`,
  `COMP-4`, `COMP-5`, `BINARY`, big-endian): a plain decimal with the implied point and `P` scaling applied,
  `-12345.67`. Declared types go to the Bronze source types (`decimal(9,2)`, `integer`); Silver casts.
- `COMP-1` and `COMP-2`: IBM hexadecimal floating point in EBCDIC files, IEEE in ASCII files. `NATIONAL`: UTF-16.
  DBCS (`PIC G`), `INDEX` and `POINTER` items: hex, since they mean nothing outside the program that wrote them.
- A numeric field of spaces (or low-values, for packed) is empty: no amount was written.
- `OCCURS DEPENDING ON` reads its counter from the record, so what follows moves. A counter that is not a number
  reads the most occurrences.
- Rows locate as `record=12` (`line=12` for lines). The table's locator holds the layout name, its length, the
  framing and the code page.

### 5. Nothing is dropped
- Bytes that are not a value of their item stay in the cell as hex (`x'F0F0F1C1'`), and each column's count is a
  warning.
- A record shorter than its layout reads the missing bytes as spaces, with a warning.
- Bytes beyond the layout (a longer line or RDW record, or slack after an `OCCURS DEPENDING ON`) go to a `_rest`
  column (hex in EBCDIC files) with a warning. Spaces and low-values there are padding, not data.
- The bytes after the last whole record (a partial record, or a descriptor that breaks the chain) are a row of
  `quarantined rows` with the reason, the byte count and up to 64 KB of them as hex.

## Consequences
- A mainframe extract arrives as a zip of its data files and their copybooks; each data file gives a table, named
  after its record. The upload centre labels the parser "Fixed-width (copybook)".
- A data file uploaded without its copybook is still quarantined `UNSUPPORTED_FORMAT` (binary) or read as delimited
  text. The upload pages (P1-T12a) should say "send the copybook in the same zip, with the same name".
- The sandbox's memo transport carries a third kind of file; its size limit is the parser's 1 MB.
- Not done:
  - a copybook kept per source (P1-Q8), and copybook `COPY … REPLACING` (the statement is counted and ignored);
  - block descriptor words (`RECFM=VB` kept with blocks) and spanned records: such a file reads as fixed length and
    its values go to hex;
  - little-endian `COMP-5` from ASCII systems (read big-endian, as on z/OS and Micro Focus `COMP`);
  - code pages other than 037, 500 and 1140 (CP1047 is refused by name, so it is not read wrongly);
  - per-record-type layouts (several 01 records chosen by a type field): every alternative's columns are filled
    from every record, and the reader picks the ones that apply.
