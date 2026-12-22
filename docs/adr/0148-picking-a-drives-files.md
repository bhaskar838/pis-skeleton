# ADR-0148: Picking a drive's files: Google Picker for Google, DCS's own listing for the rest
- Status: Accepted (P4-T8b). Builds on ADR-0147 (drives into the file pipeline), ADR-0122 (the OAuth broker),
  P4-Q7 (only the acquire worker opens a source's credential); answers P4-Q14 and P4-Q15
- Date: 2026-12-22
- Spec references: §5.7 (entry point 4), §9 (S-08); Phase 4 plan D13, P4-T8

## Context
ADR-0147 fetches the files a drive source picked; something must pick them. The vendors' pickers run in the browser
and need a token there (Google Picker, Microsoft's file picker with MSAL.js) or a script and popup of the vendor's
(Dropbox's Chooser). The owner asked for what is right, secure and fast.

## Decision

### 1. Google Drive: Google Picker, with the browser's own short-lived token
`drive.file` reaches only the files a person opens with DCS's app through Google Picker, so the Picker is the only
way to pick them. At pick time the browser asks Google Identity Services' token client for its own token (the same
app and scope; a second consent the first time), keeps it in memory for the Picker alone (`lib/google-picker.ts`)
and sends only the picks to `PUT /v1/sources/{id}/files`. The server's token never reaches a browser.
`GET /v1/sources/{id}/picker` answers the public values: the Google app's client ID, a browser API key restricted to
the Picker API and the web app's address, and the Cloud project number (panel: `electricals.google_picker_api_key`,
`electricals.google_picker_app_id`, staff admins only); 503 `picker-unavailable` until they are set. The token is
never revoked from the browser: revoking would also revoke the app's grant, the server's refresh token included.

### 2. OneDrive, SharePoint and Dropbox: DCS lists the folders
Their sign-ins already read the owner's files (`Files.Read.All`, Dropbox's `files.metadata.read`), so no picker of
theirs is needed: no token in a browser, no MSAL.js, no Dropbox script. `GET /v1/sources/{id}/drive?folder=&drive=`
waits for `BrowseDriveWorkflow` on queue `acquire`, whose worker alone opens the token and calls the connector's
`browse`: OneDrive's root, the SharePoint sites the owner follows (`Sites.Read.All` added to the Microsoft app) and
their document libraries; Dropbox's folders by `list_folder` and its cursor; at most 500 entries a folder (`more`).
The listing names the owner's files, so it crosses Temporal sealed with the tenant's key (AAD purpose
`drive_listing`, record `<source>.<request>`), and control-api opens it for the person who asked; nothing keeps or
logs it. A listing the vendor refused answers its reason code.

### 3. The page
S-08's Streams tab is **Files** for a drive source (`components/sources/drive-files.tsx`): the picks, Remove (never
the last one) and Choose files, which opens Google Picker, DCS's folder browser, or in development the vendor
simulator's picker page (`/picker/<connector>`, the files its cassettes describe, posted to the opener at its origin
only; the page checks origin and a per-request channel). Only S-08 (`/sources/<uuid>`) gets Google's picker hosts in
its CSP (scripts from apis.google.com and accounts.google.com, frames from docs.google.com and accounts.google.com)
and `Cross-Origin-Opener-Policy: same-origin-allow-popups`, which the sign-in popup needs; every other page keeps the
strict headers. A drive source without picks says so on S-08. The upload centre links to the three drives.

## Consequences
* One browser token in the whole product, short-lived, Google's, for its picker; P4-Q14 resolved.
* Dropbox's app needs full Dropbox access with read scopes (P4-Q15), and production approval with the other apps.
* SharePoint libraries are reached through followed sites; a site the owner does not follow is not listed.
