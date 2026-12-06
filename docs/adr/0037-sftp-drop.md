# ADR-0037: SFTP drop through our own gateway
- Status: Accepted (P1-T9b)
- Date: 2026-12-06
- Spec references: §5 entry point (3) ("SFTP drop (per-tenant chrooted user)"), S-05 ("SFTP credentials"), P1-T9
  ("SFTP (per-tenant chroot, SSH keys)"), §8 (malicious uploaded file); plan D6 (`sftp-gateway` on asyncssh,
  EPL-2.0: key-only, one virtual chroot per tenant, stream to staging, start `IngestFileWorkflow` on close; AWS
  Transfer Family stays an option for production), plan §2 (SFTP host and port shown to tenants are panel settings);
  ADR-0011 (panel settings), ADR-0014 (browser uploads), ADR-0036 (e-mail-in: the adapter reports, control-api
  decides)

## Context
Accounting packages, ERPs and backup jobs can push an export to an SFTP server on a schedule. Many small businesses
already have such a job, or an accountant who sends files that way. SFTP is the third way files reach DCS.

An SSH server on the internet is attacked from the first minute: password guessing, scans, attempts to get a shell
or to forward ports through it. A classic setup (OpenSSH with a chrooted system user per tenant) puts tenant users on
a host, needs root to manage them, and lets a misconfiguration expose the host's files. SFTPGo is AGPL. AWS Transfer
Family costs per hour per endpoint even when idle and does not run in dev.

## Decision
### 1. A gateway that holds no files and no rules
`services/sftp_gateway` is an asyncssh server (asyncssh: EPL-2.0 OR GPL-2.0-or-later, D6). Like the mail adapter, it
decides nothing: it asks control-api on four internal routes, authenticated with `DCS_SFTP_HOOK_SECRET` (its own key,
compared in constant time; a wrong key gets 404 before the body is read; hidden from OpenAPI):

| Route | When | control-api |
|---|---|---|
| `login` | a key is offered | is this an active key of the organisation with this slug, the organisation and its SFTP source active? No side effects |
| `open` | a file is opened for writing | refuses (`key-revoked`, `org-not-active`, `source-not-active`, `too-many-uploads`, `too-many-files`, `invalid-filename`) or creates an `sftp` upload in `uploading` state with a staging key `staging/sftp/<id>`, and records the key's last use |
| `received` | the file is closed and stored | the upload becomes `uploaded`, a `sync_run` (`trigger="sftp"`) is queued and `IngestFileWorkflow` starts after commit, as after a browser upload. A key revoked meanwhile fails the upload (`key-revoked`) instead |
| `cancel` | the file will not come | `cancelled` (the client removed it) or `failed` with the reason (`transfer-interrupted`, `upload-too-large`, `transfer-out-of-order`, `transfer-failed`, `transfer-not-renamed`) |

`received` and `cancel` only reach an `sftp` upload of the organisation the named key belongs to.

### 2. Logging in
- **Public keys only.** No passwords, keyboard-interactive, host-based or GSS logins. SHA-1 signatures (`ssh-rsa`)
  are not accepted; RSA keys sign with SHA-2.
- **User name = the organisation's slug** (case-insensitive). The same key may be registered by two organisations
  (an accountant serving both): the user name says which one.
- A connection may offer 10 different keys, then it is closed. It has 30 seconds to log in. Answers are cached per
  connection, so the signed request after an accepted offer does not ask control-api again.
- No shell, exec, SCP, pty, port, agent or X11 forwarding. No configuration files are read.
- One process takes at most `DCS_SFTP_MAX_CONNECTIONS` connections (default 200) and writes at most
  `DCS_SFTP_MAX_OPEN_FILES` files at once (default 64): deployment capacity, not product limits.

### 3. A virtual, write-only folder
Nothing in the folder maps to a disk. Every SFTP request is answered from the session's memory, and every method of
asyncssh's `SFTPServer` is overridden, since asyncssh's own implementations read and write the local disk. A test
fails if an asyncssh upgrade adds a method we do not override. Paths are normalised under `/`; `..` cannot climb out
of a folder that does not exist.

- **Writing.** `open` for writing (without read or append) asks control-api for an upload. Writes stream to the
  staging key: a small file becomes one object; a larger one becomes an S3 multipart upload, one part at a time (8 MiB,
  larger when `wheels.max_upload_mb` needs more than 9 000 parts). Writes must follow each other; up to 4 MiB may
  arrive ahead of a gap (clients pipeline writes). Rewriting bytes, and writing past `wheels.max_upload_mb`, refuse
  the file.
- **Closing.** `close` stores the file and calls `received`. The client gets its answer only after that, so a
  transfer the client saw succeed is a file DCS took.
- **Temporary names.** WinSCP uploads to `name.filepart` and rclone to `name.<id>.partial`, then rename. A file closed
  under such a name waits for the rename and is handed over under the final name. If it is removed instead, or the
  session ends first, it is cancelled.
- **Dropped connections.** When a session ends with a file still open, asyncssh closes the file itself, after the
  channel is already closing. Such files are abandoned (`transfer-interrupted`), never taken as complete. A client
  that half-closes the channel while a file is open (sends EOF, keeps reading) is not told apart from a normal close:
  no client we know does this.
- **Listing.** Shows the folders made and files sent in this session (at most 10 000 entries), so clients that check
  the result of an upload succeed. Folders exist only for the session; a file is named by its last path segment.
- **Refused:** reading, deleting or renaming a file that was handed over, links, locks, `statvfs`. Accepted and
  ignored: `setstat`, `fsetstat`, `fsync` (WinSCP sets times after every upload).

### 4. Keys (S-05)
- `GET /v1/sftp` (`sources:read`): host, port and host key fingerprint from the panel, the user name, active keys.
- `POST /v1/sftp/keys` (`sources:write`): a name (1 to 80 characters) and one OpenSSH public key line. Accepted:
  Ed25519, ECDSA (P-256, P-384, P-521) and RSA of 2 048 bits or more. Refused: DSA, security-key (`sk-*`) and
  certificate keys, a body that is not the canonical encoding of a key of the declared type. The comment is
  dropped (it is often an e-mail address); the fingerprint is `SHA256:<base64>`, as `ssh-keygen -l` prints it. At
  most 20 active keys per organisation; a fingerprint is unique among them. The first key creates the organisation's
  `sftp` source (`SFTP drop`).
- `DELETE /v1/sftp/keys/{id}` (`sources:write`): revoked at once; new logins and new files are refused, and a file
  being written when the key is revoked is failed when it is closed.
- Audited: `source.created`, `sftp.key_added`, `sftp.key_revoked` (fingerprint and algorithm, never the key's
  comment), and per file `file.upload_started`, `file.received`, `file.rejected`, `file.upload_cancelled`.

### 5. Panel settings (Wheels)
- `wheels.sftp_host` (default `localhost`) and `wheels.sftp_port` (default 2222): what tenants are told. The listener
  is configured by deployment (`DCS_SFTP_LISTEN_HOST`, `DCS_SFTP_PORT`).
- `wheels.sftp_host_key` (optional): the host key fingerprint shown to tenants, so they can check it on the first
  connection. The gateway logs it at start.
- `wheels.sftp_files_per_hour` (default 1 000): files one organisation's SFTP drop accepts in any hour. Received files
  are locked for `wheels.raw_lock_days`, so this caps what a stolen key can push in, as the e-mail-in hourly cap does.
- Reused: `wheels.max_upload_mb` (largest file) and `wheels.max_concurrent_uploads` (files being written at once per
  organisation; only open SFTP transfers count, so a folder of many files is not blocked by files being ingested).

### 6. Host key
Ed25519. Outside staging and production the gateway generates it on first start into its volume (mode 0600). In
staging and production it is mounted from a secret and a gateway without it refuses to start rather than present a
new identity (P9).

## Consequences
- Tenants and their software can push files with any SFTP client; files are scanned, sniffed and parsed exactly like
  uploads. No tenant user exists on any host.
- A compromised gateway holds no tenant data beyond files in flight and no database credentials; it can only open
  uploads through control-api's rules.
- A gateway that crashes mid-file leaves an `uploading` row and possibly an unfinished multipart upload. The
  stale-upload sweeper (`ingest.sweep_stale_uploads`) expires the row after `wheels.abandoned_upload_hours` and
  removes the staging object; the bucket's lifecycle rule must abort unfinished multipart uploads (tusd needs the
  same; production bucket in P9).
- If control-api is unreachable when a file is closed, the client gets an error and sends again; the stored copy is
  swept like an abandoned upload.

## Not done here
- Resuming a transfer across sessions (WinSCP's resume reads the partial file's size, which this folder never keeps):
  the client sends the file again.
- Per-address rate limiting of failed logins across connections, and fail2ban-style blocking: at the load balancer
  or WAF in P9.
- Staging and production listener (NLB, DNS name, the host key secret): infrastructure as code in P9. AWS Transfer
  Family stays an alternative with the same control-api routes behind a custom identity provider.
- Folder structure in the file name (`exports/2026/march.csv`): files keep their last path segment.

## Alternatives considered
- **OpenSSH with chrooted system users:** tenant accounts on a host, root to manage them, and the host's own files one
  misconfiguration away.
- **SFTPGo:** AGPL-3.0.
- **AWS Transfer Family only:** no dev or CI equivalent, an hourly cost per endpoint.
- **Taking every closed file as complete:** a dropped connection or a cancelled WinSCP transfer would ingest a
  truncated file.
