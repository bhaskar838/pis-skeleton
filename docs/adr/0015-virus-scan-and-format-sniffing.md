# ADR-0015: Virus scanning in overlapping segments, and format sniffing without libmagic
- Status: Accepted
- Date: 2026-12-03
- Spec references: §5.7 (ingestion pipeline: "ClamAV scan → magic-byte sniff (don't trust extension)"), §8.8 threat
  "malicious uploaded file", §4.1 stack table (python-magic), P1-T2b; ADR-0011 (panel and deployment-owned values)

## Context
Every received file passes a virus scan and a format check before any parser opens it (Phase 1 plan §2: "virus
scanning is always on, a security floor, not a switch"). Two facts shape how:

1. **clamd cannot take our largest files in one piece.** Uploads reach 20 GB (panel `wheels.max_upload_mb`). clamd's
   `INSTREAM` command spools the stream to its own disk and refuses anything past `StreamMaxLength` (default 100 MB).
   Its scan engine does not scan files above about 2 GB (`MaxFileSize`). Raising the limits to 20 GB is not possible.
   Quarantining every file above the limit would refuse the big CSV, JSON and SQL exports customers bring.
2. **The SPEC lists python-magic (libmagic) for sniffing.** libmagic is a native library: missing on Windows dev
   machines, a different version (and different answers) on each platform. For the formats we route, its answers
   are generic (`application/zip` for xlsx/docx/ods/bacpac, `application/x-ole-storage` or `CDF V2` for xls/doc/msg,
   `text/plain` for CSV/QIF/MT940/IIF), so we would need our own disambiguation on top anyway.

## Decision
### Scanning (`parse_worker/scan.py`, activity `ingest.scan`)
1. The worker streams the landing object from S3 to clamd (`zINSTREAM`, 1 MiB frames), never through local disk.
2. **Files larger than one segment are scanned as consecutive segments that overlap by 1 MiB.** The segment size is
   the deployment-owned setting `clamav_segment_mb` (default 512 MiB). clamd's limits are set in
   `infra/clamav/clamd.env` (`StreamMaxLength` / `MaxFileSize` 520M, `MaxScanSize` 2000M) and must stay above a
   segment plus the overlap. A file up to 512 MiB is scanned whole, with all of clamd's format-aware checks.
   For larger files each segment is scanned as raw bytes. Byte signatures and embedded containers (a zip inside a
   segment is found and opened, verified with a real clamd) are still seen. A signature that crosses a segment start
   is seen whole thanks to the overlap (also tested with a real clamd). Checks that need the whole file's structure
   are lost above 512 MiB; those files are data exports in practice, and archives are re-scanned member by member
   when P1-T8a expands them.
3. `AlertExceedsMax yes`: when clamd skips part of a stream (an archive bigger than `MaxScanSize`, too many files,
   too deep), it says `Heuristics.Limits.Exceeded.*` instead of a silent `OK`. These are recorded in the run's stats
   (`scan.limits`), not treated as malware. Real signatures still win because `HeuristicScanPrecedence` stays off.
4. Any other signature: the file is quarantined with `MALWARE_DETECTED`. Nothing sniffs, parses or previews it. The
   signature name is kept in the run's stats and in the `file.quarantined` audit event. The bytes stay in the
   immutable landing zone (they are evidence, and nobody can download landing objects).
5. clamd unreachable or answering `ERROR`: the activity raises and Temporal retries for about 35 minutes (clamd
   restarts and database reloads). A stream that exceeds `StreamMaxLength` means the segment setting and clamd
   disagree: a non-retryable `ScanLimitError` fails the run at once (`INTERNAL_ERROR`) instead of retrying.
6. The client reads clamd's reply while it is still sending, because a reply left unread when clamd resets the
   connection can be lost (seen on Windows; possible anywhere).
7. The worker runs at most `ingest_max_concurrent_activities` (default 8) activities at once, which bounds the disk
   clamd uses for spooled segments (8 × 513 MiB).

Settings: `clamav_host`, `clamav_port`, `clamav_segment_mb`, `clamav_timeout_s`, `ingest_max_concurrent_activities`
are **deployment-owned** (listed in `DEPLOYMENT_OWNED`): they follow the scanner deployment. There is deliberately no
panel switch to turn scanning off.

### Sniffing (`parse_worker/sniff.py`, activity `ingest.sniff`)
1. **Pure Python, no libmagic.** A closed list of format IDs (`sniff.MIME`) that the parser registry (P1-T3a) maps to
   families. Unknown bytes are `binary` and get quarantined as `UNSUPPORTED_FORMAT`.
2. Order: ZIP containers (OOXML by its parts: xlsx / xlsm (`macros`) / xlsb / docx / pptx; ODF and EPUB by the
   `mimetype` entry; iWork; bacpac; plain zip, `encrypted` if any entry is), OLE2 containers via `olefile`
   (xls, `encrypted` from the BIFF FILEPASS record; doc, `encrypted` from the FIB; ppt; msg; password-protected
   OOXML), then binary signatures (parquet, avro, orc, arrow, sqlite, mdb/accdb, dbf, sav, sas7bdat, xpt, dta,
   pg_dump, MSSQL backup, pst, images, compressed archives, executables), then text (BOM, UTF-16 without BOM,
   EBCDIC, then content markers: JSON / NDJSON, XML subtypes (OFX, CAMT.053, Tally, SpreadsheetML), HTML, RTF,
   vCard, iCalendar, e-mail, mbox, QIF, IIF, MT940, SQL dumps, YAML).
3. ASCII magic numbers (`TAPE`, `ORC`, `PAR1`, `$FL2`, `PGDMP`, `!BDN`) must be followed by binary bytes, so a CSV
   whose header starts with those letters stays text.
4. **The extension never overrides the bytes.** It only picks between text formats that share their bytes with
   plain text (`.yaml`, `.iif`, `.sql`, `.log`, `.cpy`). The file name is read from the database inside the
   activity, so it never enters Temporal's history; only the extension is returned.
5. Reads go through a seekable range reader over S3 with a 64 KiB block cache and a 32 MiB budget per file, so
   `zipfile` and `olefile` read only the directories they need. A directory over budget means "archive", not error.
6. Route: `empty` → `EMPTY_FILE`, `encrypted` → `ENCRYPTED_FILE`, `corrupt` → `CORRUPT_FILE`, everything else →
   `UNSUPPORTED_FORMAT` until the registry exists.

## Consequences
- The same sniffing answer everywhere (Windows dev, CI, the Linux image); every rule is a unit test with crafted bytes,
  including hand-built OLE2 files (`parse_worker.testing.make_cfb`).
- New formats need a rule here (and a fixture) before the registry can route them; libmagic's long tail of
  formats we would quarantine anyway is not missed.
- Files above 512 MiB get a weaker scan than smaller ones (raw segments). This is recorded per run
  (`scan.segments`); the alternative was refusing them.
- One more container on the dev stack (clamd, about 1.2 GB of memory with `ConcurrentDatabaseReload no`). The
  integration tests start their own clamd with the same `clamd.env`.
- P1-T8a must scan every archive member it extracts before routing it.
