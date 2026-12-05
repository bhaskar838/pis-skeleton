# ADR-0024: Archive expansion with bomb limits
- Status: Accepted (P1-T8a)
- Date: 2026-12-04
- Spec references: §5.7 (pipeline: "archive? recurse (limits: depth 5, ratio 100:1, 10k entries, 50 GB expanded)";
  format registry: Archives `.zip .7z .rar .tar .tgz .gz`, recursive with bomb limits), §4.1 (stack: `py7zr`,
  `rarfile`), §8 (malicious uploaded files: archive bomb limits, sandboxed parsers), §15 P1 tests (zip bomb, nested depth, path traversal `../../`, EICAR); plan D2
  (parse sandbox); ADR-0011 (panel settings), ADR-0013, ADR-0015, ADR-0017

## Context
An archive is not a table. It is a container of files, and each of those files can be any format, including
another archive. Archives also carry most of the classic attacks on file pipelines:
- **bombs:** a few kilobytes that expand to terabytes, or nest archives so each level multiplies the last;
- **path traversal:** an entry named `../../etc/cron.d/x` that writes outside the target directory;
- **links:** a symbolic link that points at a secret, then a file written through it;
- **malware** packed inside, where a scan of the outer bytes may not look.

The pipeline so far handles one file, one parser, one batch. This task decides who decompresses hostile bytes,
how far, how members join the batch, and what the customer sees.

## Decision
### 1. One upload, one batch, one step
- `ingest.route` sends `zip`, `tar`, `gzip`, `bzip2`, `xz`, `zstd`, `7z` and `rar` to the new activity
  `ingest.archive` instead of `ingest.parse`. E-mail files (`eml`, `msg`, `mbox`, `pst`) go there too: their
  attachments are the members (ADR-0032). Encryption found by sniffing stops the upload first
  (`ENCRYPTED_FILE`), as for any other file.
- `ingest.archive` does all of the work for the whole tree:
  1. expands it level by level;
  2. scans, sniffs and routes every member;
  3. expands inner archives depth-first;
  4. parses the leaves once the whole tree is expanded and clean.
- Every dataset joins the upload's one batch. Numbers continue across members (`t001_…`, `t002_…`).
- One parse report covers the batch. It adds an `archive` section, and each dataset names its member
  (`archive_member`). The manifest's connector is `archive/1`, and each stream's `source_locator` adds
  `archive_member`. Each dataset still names its own parser in the Parquet footer.
- **Why one activity, not a child workflow per member:**
  - Member names never enter Temporal's history. The workflow gets counts (`ArchiveOutcome`), as it does for
    tables.
  - The bomb budget covers the whole tree in one place.
  - A retry numbers and stores the same objects, because the order is the archive's own.

  The cost is that a retry expands the whole archive again. The activity has 12 hours and heartbeats every
  2 minutes; its retry policy waits out the sandbox and clamd, and does not retry `SANDBOX_NOT_ISOLATED` or
  `SCAN_LIMIT_ERROR`.

### 2. Expansion runs in the sandbox
- The protocol gains the op `expand`: one archive level per job, under the job's address-space, CPU and file-size
  limits (ADR-0013). Decompressors meet hostile bytes there, as parsers do.
- The worker drives the recursion, so every member is scanned before anything opens it.
- The job writes members as `m000001`, `m000002`, … and describes them. The server and then the worker check the
  description (`expansion_from_dict`):
  - file names must match the pattern;
  - sizes must match the files;
  - counts and bytes must fit the limits that were sent.
- **Engines:**
  - zip: `zipfile`;
  - tar: `tarfile`, in one streaming pass;
  - gzip, bzip2, xz and zstd: the standard decompressors and `backports.zstd`. If the first block is a tar header,
    the tar is expanded in the same step (`.tgz` is one level, not two);
  - 7z and RAR: libarchive's `bsdtar` rewrites the entries as a pax tar stream, which is then read like any tar.
- **libarchive instead of `py7zr` and `rarfile` (spec §4.1).** One BSD-2-Clause tool reads both formats, RAR5
  included, as a stream. `rarfile` itself shells out to `unrar` or `bsdtar`, and `py7zr` is LGPL. The runtime image
  installs Debian's `libarchive-tools`. Windows 10 and later ship `bsdtar` as `tar.exe`, which the developer tests
  use.

### 3. Names are labels, never paths
- Nothing is ever written under a name from the archive.
- Names are cleaned for the locator:
  - `\` becomes `/`;
  - leading `/`, `./` and drive letters are dropped;
  - control characters and bytes that are not UTF-8 become U+FFFD;
  - names are capped at 1,000 characters.
- A name with a `..` component is refused (`UNSAFE_ARCHIVE_ENTRY`), and its bytes are never written.
- Symbolic and hard links, devices and FIFOs are never followed. They are counted (`links`).
- A bare compressed file's member takes the name stored in the gzip header. Otherwise it takes the upload's name
  without the suffix: `sales.csv.gz` gives `sales.csv`, and `data.tgz` gives `data.tar`.
- An inner archive's boundary is written `!/`, as in `inner.zip!/data/sales.csv`.
- The parse report keeps the full path. The manifest keeps the last 1,024 characters (its limit for a locator
  value), marked with a leading `…`.

### 4. Bomb limits (panel, Wheels)
| Setting | Default | Meaning |
|---|---|---|
| `wheels.archive_max_depth` | 5 | Archives inside archives, in levels (a zip in a zip is two; a `.tar.gz` is one) |
| `wheels.archive_max_entries` | 10,000 | Entries read in the whole upload: files, folders and links |
| `wheels.archive_max_expanded_gb` | 50 | Bytes the whole upload may expand to |
| `wheels.archive_max_ratio` | 100 | Expanded bytes as a multiple of the upload's size, once past 64 MB |

- **One budget for the whole tree.** Each expansion gets what is left of it, so nesting cannot multiply it.
- **Metered as read.** Every entry header and every decompressed byte counts as it is read. Declared sizes are
  never trusted. A zip's central directory is counted before anything is read.
- **The ratio applies only above 64 MB** of expanded data. Small, very compressible files (a CSV of zeros) are
  never stopped.
- **The member list must fit one protocol frame** (8 MiB of JSON). Many very long names stop the upload the same
  way.
- A crossed limit quarantines the whole upload with `ARCHIVE_LIMIT_EXCEEDED`. The detail names the panel limit
  ("archives are nested more than 5 levels deep") and never names a file.

### 5. Every member is treated like a received file
- Each member is hashed (SHA-256) and scanned by clamd in segments (ADR-0015). It is then sniffed and routed by
  the same function as `ingest.route` (`pipeline.route_decision`).
- Malware in any member quarantines the whole upload with `MALWARE_DETECTED`. Nothing has reached Bronze yet,
  because parsing starts only after the whole tree is clean. The signature goes into the run's stats and the
  audit event, as for a file that is infected itself.
- **Member outcomes:**
  - `parsed`: the member gave datasets;
  - `archive`: the member was expanded;
  - `quarantined`, with a reason. The router's reasons are `UNSUPPORTED_FORMAT`, `ENCRYPTED_FILE`,
    `CORRUPT_FILE` and `EMPTY_FILE`. A parser's reasons also apply, and so does `UNSAFE_ARCHIVE_ENTRY`.
- A document or image member is parsed on another queue (ADR-0028, ADR-0030). It is handed over to the
  parse-docs workers, which finish the batch (ADR-0031); the main sandbox never receives it.
- The upload is ingested if any member gave a dataset. The customer sees the quarantined members' counts in the
  run stats, and their names in the parse report.

**Whole-upload quarantine reasons:**
| Reason | When |
|---|---|
| `MALWARE_DETECTED` | any member, at any depth |
| `ARCHIVE_LIMIT_EXCEEDED` | any limit in §4 |
| `ENCRYPTED_FILE` | the upload itself has password-protected entries |
| `CORRUPT_FILE` | nothing in the upload itself can be read |
| the members' shared reason | no member gave a dataset, and they all failed for one reason |
| `NO_TABLES_FOUND` | no member gave a dataset (mixed reasons, or no files at all) |

An inner archive that is encrypted or unreadable is quarantined as a member; its siblings carry on.

### 6. Damage and encryption
- A stream that breaks off keeps the members completed before the break (`damaged`). Decompressed data is read as
  it becomes available (`read1`), so a break loses at most the member it falls in.
- Damaged zip entries (bad CRC, broken deflate) are refused as `CORRUPT_FILE`, and the other entries are still
  extracted. A compression method `zipfile` lacks (Deflate64, zstd, PPMd) is `UNSUPPORTED_FORMAT` for that entry.
- Password-protected zip entries make the archive `ENCRYPTED_FILE`. libarchive reports encrypted 7z and RAR data
  only as "(null)", so sniffing finds them from their headers instead:
  - the AES coder in a 7z header;
  - the encryption flags of RAR4 and RAR5 headers, walked for up to 64 files, because the first file may be plain.
- An archive libarchive reads no entry from is `CORRUPT_FILE`. Random bytes after a RAR signature sometimes read as
  an empty archive with exit status 0.

### 7. What is kept where
- **Temporal history:** `ArchiveOutcome`, counts only. That is entries, members, inner archives, depth, expanded
  bytes, members parsed, members quarantined per reason, links, damaged archives, the signature and the scan
  limits.
- **Parse report** `archive` section: version, entries, expanded bytes, depth, links, damage, and every member.
  Each member has `n`, `path`, `parent`, `depth`, `size`, `sha256`, `format`, `outcome`, `reason`, `parser` and
  `datasets`. ADR-0025 adds `companion_of` and the outcome `companion` (a dBase table's memo and index files).
- **Worker disk:** the expanded tree lives on parse-worker's working disk while the activity runs (`TMPDIR`,
  compose volume `ingest-work`). That disk needs room for `wheels.archive_max_expanded_gb` plus one member's
  Bronze output.

## Consequences
- **Web:**
  - reasons for `ARCHIVE_LIMIT_EXCEEDED` and `UNSAFE_ARCHIVE_ENTRY`;
  - the live step "Unpacking the archive";
  - table locations read "books/q1.xlsx in inner.zip in all.7z, Sheet Jan".
- **Panel:** the four Wheels settings above.
- **Image:** `libarchive-tools` in the Python runtime image (BSD-2-Clause).
- **Compose:** parse-worker gets the `ingest-work` volume and `TMPDIR`.
- **Corpus:** `tests/corpus/archive/` holds RAR and encrypted 7z samples from libarchive's test suite
  (BSD-2-Clause). `NOTICE.md` credits them. The tests write zip, tar, compressed files and a 7z themselves.
- **Tests:**
  - every engine, with names, links, damage, encryption and every limit;
  - the sandbox op and the client's distrust of it;
  - the workflow branch;
  - the manifest and the report;
  - end to end with a real clamd and sandbox, from a mixed zip into the tenant registry, including a retry;
  - EICAR two archives deep, the three bomb limits, and uploads with nothing to parse.
- clamd also unpacks archives when it scans the upload itself. The second, per-member scan costs time, but it does
  not depend on clamd's own archive limits or formats.
- **Not done, and why:**
  - **Split archives** (`.z01`, `.part1.rar`, `.7z.001`) arrive as separate uploads and are not joined.
  - **Self-extracting archives** (`.exe`) are not sniffed as archives.
  - **Passwords:** password-protected archives are never opened. There is no way to supply a password yet.
  - **Other archive formats** that libarchive reads (cpio, ar, ISO 9660, LHA) are not routed yet.
  - **Zip entries compressed with zstd, Deflate64 or PPMd** are refused (`UNSUPPORTED_FORMAT`). The standard
    `zipfile` lacks them. libarchive could read some of them later.
  - **SAS catalogs** in the same archive as their data file are not paired yet (ADR-0023).
  - **A retry repeats the whole archive** (§1).
