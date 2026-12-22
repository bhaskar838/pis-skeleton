# ADR-0147: Cloud drives: picked files fetched when they change, into the file pipeline
- Status: Accepted (P4-T8a; the pickers in the browser are P4-T8b). Builds on ADR-0116 (the Connector SDK), ADR-0122
  (the OAuth broker), ADR-0117 (the acquire worker), ADR-0037 (SFTP's hand-over), ADR-0126 (the egress guard)
- Date: 2026-12-22
- Spec references: §5.7 (entry point 4), §5.3.1; Phase 4 plan D13, P4-T8

## Context
D13: Google Drive and Sheets, OneDrive and SharePoint, and Dropbox feed `IngestFileWorkflow`; a picked file becomes
a source whose sync fetches what changed, with the least access each vendor offers. A drive's data are files, not
records: Connector Spec v1 has no word for that, its settings cannot hold a list of picked files, and the acquire
worker may not write uploads.

## Decision

### 1. A drive is a connector whose stream is files
`connectors/google_drive` (Drive and Sheets), `connectors/onedrive` (OneDrive and every SharePoint library, by drive
and item ID, through Graph) and `connectors/dropbox` keep to Connector Spec v1 unchanged: an OAuth sign-in through
the broker, no settings, one stream `files` read whole. So sign-in, `TokenWorkflow`, schedules, freshness, the
check and S-08 work as for any API source. Their class is the SDK's `DriveConnector` (`dcs_connector_sdk.drive`,
outside the contract): `stat` answers a picked file's current version (Drive's checksum, or `version` for a Sheet;
Graph's `cTag`; Dropbox's `content_hash`), `download` its bytes in chunks, refused past the deployment's upload limit
(`wheels.max_upload_mb`, `file_too_large`). A Google Sheet is exported as an Excel workbook (Google's limit, 10 MB,
read as `file_too_large`); other Google documents hold no table and are refused.

Providers: `google` adds `drive.file` (only files the owner opens with DCS through Google Picker); `microsoft` is new
(the common authority, PKCE, rotating refresh tokens, `Files.Read.All` and `offline_access`: `Files.Read` reaches
only the owner's own OneDrive, not a SharePoint library they pick); `dropbox` is new (PKCE, offline, static refresh;
`files.metadata.read`, `files.content.read`, and `account_info.read` for its check).

### 2. Picks beside the settings
Picks are not settings: `PUT /v1/sources/{id}/files` (`sources:write`, a drive source only, 409 `not-a-drive`
otherwise) replaces them, 1 to 50 `{id, name, drive_id?}` by the SDK's own rules (`picks_of`), kept in the source's
config beside its settings and shown in `ApiSourceOut.files`; audited as `source.updated` with their count, never a
name. The acquire worker hands them to the connector with the settings.

### 3. The sync: fetch what changed, hand it over, then remember it
`acquire.extract` for a drive (`drives.py`): the check, then each pick's `stat`; a file whose version differs from
the one kept in `sync_state` (stream `files`, cursor `{"versions": {pick: version}}`) is streamed to a temporary
file, hashed, and put in the staging prefix as `drive/<tenant>/<upload>`, where the upload ID is a UUIDv5 of the
run, the pick and its version. A failing file (gone, no longer shared, too large) is counted by its reason and
the others go ahead. No manifest: the file pipeline lands each file.

`SyncSourceWorkflow`, only when files were fetched: `sources.drive_files` on the control worker (which may write
uploads; the acquire worker may not) makes each an `upload` (channel `drive`, `uploaded`) with a queued `sync_run`
(trigger `drive`) and audits `file.received`, keyed by the upload ID so a retry makes nothing twice; the workflow
starts each `IngestFileWorkflow` as an abandoned child under its usual ID; then `acquire.commit_files` keeps the
versions. A failed hand-over keeps none, so the files are fetched again. A file that failed leaves the run `partial`
by its reason. Control migration 0026 adds `drive` to `upload.channel` and `sync_run.trigger`.

### 4. Download hosts
OneDrive's content answers 302 to a pre-signed address on the tenant's own host. A connector's `HOSTS` may now name
`*.<domain>`: any subdomain of it (never a whole top-level domain), still at public addresses and over https only.

## Consequences
* Each fetched file is an upload of the drive source: S-08 lists them with its runs, and they dedupe, scan, parse,
  profile and map as uploads do.
* The pickers in the browser (P4-T8b) fill `PUT .../files`; they raise P4-Q14 and P4-Q15. Until then picks come from
  the API alone, which is enough for the simulator and tests.
* Only `stat` and `download` reach a drive: DCS never lists a drive's files.
