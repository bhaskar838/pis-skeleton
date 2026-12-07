# ADR-0040: Parser switches, OCR languages and M-03 sources
- Status: Accepted (P1-T12c)
- Date: 2026-12-07
- Spec references: §9.3 M-03 (tenant detail: sources, pipeline status), Phase 1 plan §2 (Wheels settings); ADR-0011
  (control panel), ADR-0024 (one routing rule for files and archive members), ADR-0028 / ADR-0030 (documents and
  images in the parse-docs sandbox), ADR-0033 (copybooks), ADR-0039 (sources, runs and retry)

## Context
Phase 1 plan §2 lists the Wheels settings Floor 1 adds. Two were still missing: switching parser families on and off,
and the OCR languages. A switch is an operator's safety valve: when a parser misbehaves (a crash loop, a
vulnerability report in one of its libraries, a flood of one file type), staff stop it without a deployment. The OCR
languages were a constant in the parse-docs engine (`eng`, `hin`).

M-03 (tenant detail) showed the organisation, its database, key, members and audit, but nothing about its data
coming in. Staff answering a support request had to ask the customer what happened to a file.

## Decision
### 1. A `set` setting type
A `set` setting holds some of its declared `choices`. The panel sends the ticked ones in any order; the API keeps them
in the order the choices are declared, each once, and refuses unknown choices. `min` is the fewest that may be picked
(0 when unset). `ConfigRegistry.get_list` reads one. The admin console edits a set as a checkbox per choice.

### 2. `wheels.parsers_off`: a switched-off family quarantines, it never falls back
The choices are the parser families of the build, the names in `default_registry()` (delimited, spreadsheet,
structured, columnar, statistical, sqlite, access, dbf, tally, quickbooks, bank, contacts, email, copybook,
documents, images, restore, mssql), plus `archive` for the archive step. A unit test keeps the catalog and the
registry the same. Default: none switched off.

`route_decision` reads the switches. What a switched-off family would read is quarantined with the new reason
`PARSER_DISABLED`. It is not handed to a more general parser: a CSV with `delimited` off is not read as anything
else, because a different parser gives different tables and the customer would not know why.
- The file's own problems win over a switch: an empty, encrypted or corrupt file keeps its reason, and a format no
  parser reads stays `UNSUPPORTED_FORMAT`.
- Containers are switched by kind: `email` stops e-mail files (`.eml`, `.msg`, `.mbox`, `.pst`), `archive` stops
  archives and compressed files. Each is checked before expansion.
- Archive members are routed by the same rule (ADR-0024), with the switches read once per archive. With `copybook`
  off, a copybook and the data files it would read are all quarantined `PARSER_DISABLED`, not left to the delimited
  parser. A dBase table with `dbf` off is quarantined, so its memo and index files are quarantined as files without a
  table, as before.
- An archive whose members are all switched off is quarantined `PARSER_DISABLED` (the members' one shared reason).
  If its members stopped for different reasons it is `NO_TABLES_FOUND`, as before.
- The switches are read when each file or archive is routed (the panel cache keeps values for a few seconds). Files
  already past routing, including members already handed to another queue, finish.
- Virus scanning is not a switch (security floor, plan §2).

`PARSER_DISABLED` is a retryable reason (ADR-0039 §4): the stored original runs again from S-09 once the family is
back on. The customer sees "Paused on our side": nothing needs to be sent again.

### 3. `wheels.ocr_languages` travels with the parse job
The choices are the Tesseract languages installed in the parse-docs image (`eng`, `hin`). The default is both, and at
least one must stay picked. Adding a language is an image change plus a catalog choice.

For a `documents` or `images` job, the worker reads the setting and sends it in the sandbox request as `ocr`, a list
of codes. Other parsers get nothing. The sandbox checks the shape only (three lowercase letters with an optional
`_suffix`, such as `chi_sim`; at most 8 codes) and refuses anything else as `BAD_REQUEST` before a byte is read. It
removes repeats and passes the codes to the parser as `ParseSource.ocr_languages`. The parse-docs engine gives them
to Tesseract. A request without `ocr` (an older worker) gets the image's own default, `eng` and `hin`. The protocol
change is additive. The sandbox protocol is internal and is not a contract in `/contracts`.

### 4. M-03 shows sources and the newest runs, without names
`GET /v1/admin/tenants/{id}` adds `sources` and `recent_runs`:
- `sources`: each source's channel, status and the numbers S-01 shows (files, runs, rows, problems, last success,
  latest run's status and time);
- `recent_runs`: the 20 newest runs across sources, with status, trigger, outcome, reason code, attempt, size, sniffed
  format, parser, rows and datasets.

Source names, file names and the sandbox's detail text are left out. Customers write the names, and they may name
people. The reason codes tell staff what happened. The view is the same audited `staff.tenant.viewed`
(scope: metadata) as the rest of M-03.

## Consequences
- Switching a family off does not touch what is already ingested. Switching it on again does not rerun anything by
  itself: customers (or staff, with a break-glass session in a later phase) retry the paused runs.
- A switched-off family also stops a tenant's retries of those files: they quarantine again with the same reason.
- `PARSER_DISABLED` is customer-visible, so switching a family off for long should come with a status-page notice.
  Status pages arrive in a later phase.

## Alternatives considered
- **Fall back to a more general parser:** the customer would get different tables with no reason given, and the
  switched-off parser's bug might simply move to the fallback.
- **Switches per tenant:** feature flags already scope per organisation. This switch is a platform safety valve and
  is the same for everyone.
- **Free-text OCR languages:** a language missing from the image fails every OCR job at run time. Choices only offer
  what the image has.
- **Show source and file names to staff:** support would be quicker, but names are customer data. Staff see them only
  with a break-glass session (P9).
