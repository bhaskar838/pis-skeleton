# ADR-0036: E-mail-in addresses and the mail-in adapter
- Status: Accepted (P1-T9a)
- Date: 2026-12-06
- Spec references: §5 entry point (2) ("a unique email-in address per tenant (`<tenant>.<token>@in.dcs-pis.app`,
  sender allowlist)"), S-05 ("email-in address"), P1-T9 ("SES inbound → S3 → workflow"), §8 (malicious uploaded
  file), §8.6 (no message bodies); plan D7 (`InboundMail` adapter; aiosmtpd in dev instead of Mailpit), P1-Q2 (the
  domain is the panel setting `wheels.email_in_domain`, `in.dcs.local` for now); ADR-0011 (panel settings),
  ADR-0014 (browser uploads), ADR-0032 (e-mail files: attachments expanded as archive members), ADR-0017 (manifest)

## Context
Many small businesses keep their records in a mailbox: supplier invoices, bank statements and exports arrive as
attachments. Forwarding them to an address is easier than downloading and uploading each one.

The pipeline can already read a whole message: an uploaded `.eml` is scanned, its attachments are expanded like
archive members (ADR-0032) and parsed like uploaded files, and its headers become a `messages` table. E-mail-in
only has to get the message, as it arrived, into staging, decide whether to take it, and start the same ingest
workflow as a browser upload.

Mail from the internet is hostile by default. Anyone can send to an address, and anyone can write any `From:`
header. Received files are kept under Object Lock and cannot be deleted, so a flood of junk would be stored for
good. The address must be hard to guess and easy to replace, and only senders the organisation trusts may use it.

## Decision
### 1. One address per organisation
- **Format** `<organisation>.<token>@<domain>`. The organisation part is the slug's letters and digits joined by
  hyphens (at most 40 characters), so people recognise the address. The token is 12 base32 characters (60 random
  bits from `secrets`), so the address cannot be guessed from the slug. The domain is the panel setting
  `wheels.email_in_domain` (new setting type `domain`). It is `in.dcs.local` for now and becomes a real domain with
  MX records before staging (P1-Q2), with no code change.
- **One per organisation** (unique index on `inbound_address.org_id`). Creating it also creates the organisation's
  `email` source (`Source(channel="email", name="E-mail in")`), under an advisory lock so two clicks make one.
- **Rotate.** `POST /v1/inbound-address/rotate` draws a new token. The old address stops working at once: its local
  part no longer exists, so mail to it is refused as `unknown-recipient`.
- **Turn off / on.** `PATCH /v1/inbound-address {status}`. A disabled address refuses everything (`address-disabled`).
- **Routes** `GET` (`sources:read`) and `POST`, `PUT /allowed-senders`, `POST /rotate`, `PATCH` (`sources:write`),
  all through `TenantContext` (`org_tx`) and audited: `source.created`, `inbound.senders_changed` (the count only:
  the entries are other people's addresses), `inbound.address_rotated`, `inbound.status_changed`.

### 2. Who may send
- **Members.** The login address of every active member of the organisation. Removing a member removes them.
- **Allowlist.** Up to 100 entries, each a mailbox (`ap@vendor.example`) or `@domain` (`@vendor.example`, every
  mailbox of exactly that domain, not its subdomains). Stored lowercase, sorted and deduplicated.
- **Exactly one `From` mailbox.** A message with no `From`, several, or one that is not a plain `local@domain`
  (quoted local parts, IP literals) is refused as `sender-not-allowed`.
- **Proof that `From` is genuine** (staging and production). Anyone can write a member's address in `From`, so the
  receiver's verdicts must back it:
  - DMARC `PASS` proves the `From` domain.
  - Without a DMARC policy, SPF `PASS` counts only when the envelope sender (`MAIL FROM`) is in the `From` domain
    itself. A spoofer's own domain passing SPF proves nothing about the `From` address.
  - Otherwise the message is refused as `sender-not-verified`.
  - The dev SMTP receiver checks nothing and sends no verdicts. Messages without verdicts are accepted only outside
    staging and production (`is_production_like`).

### 3. The adapter reports, control-api decides
The mail adapter (`services/mail_in`) holds no rules and no database access. It talks to two internal routes,
authenticated with `DCS_MAIL_HOOK_SECRET` (a constant-time comparison; a wrong key gets 404 before the body is read)
and hidden from the OpenAPI document:

1. **`POST /internal/mail/accept`**: message ID, size, envelope sender, `From` mailboxes, subject, recipients, and
   the receiver's verdicts. For each recipient, control-api refuses or creates an upload in `uploading` state with
   a staging key (`staging/mail/<id>`). Refusals are checked in this order:
   1. `unknown-recipient`: not one of our addresses (wrong domain, or no such local part);
   2. `address-disabled`;
   3. `org-not-active`;
   4. `malware`: the receiver's virus verdict is `FAIL`;
   5. `message-too-large`: over `wheels.email_in_max_message_mb` (default 25, at most 40: SES's limit);
   6. `sender-not-allowed`: not exactly one `From` mailbox;
   7. `sender-not-verified` (§2);
   8. `sender-not-allowed`: neither a member nor on the allowlist;
   9. `too-many-messages`: `wheels.email_in_messages_per_hour` (default 100) e-mailed uploads for this address in the
      last hour.
2. The adapter writes the raw message to each accepted staging key. It skips uploads that are no longer
   `uploading`: those were finished by an earlier attempt.
3. **`POST /internal/mail/received`**: the message ID and the bytes written per upload. A size that differs from the
   one offered fails the upload (`transfer-size`). Otherwise the upload becomes `uploaded`, a `sync_run`
   (`trigger="email"`) is queued and `IngestFileWorkflow` starts after commit, as after a browser upload.

**Idempotency.** The upload is unique on `(source_id, inbound_message_id)`. The same message for the same address
always finds the same upload, so a redelivery returns the first answer and stores nothing twice.

**A refused message is not stored.** The address keeps `refused_count`, `last_refused_at` and the last reason, which
S-05 shows. The audit event `inbound.message_refused` records the reason and the sender's domain only, never the
sender, the recipients or the subject.

### 4. What is stored, and the pipeline
- **One upload per message and recipient organisation**, holding the raw message: channel `email`, content type
  `message/rfc822`, file name from the subject (`March invoice.eml`, slashes made hyphens; `e-mail.eml` when there
  is no usable subject).
- From `uploaded` on, it is an ordinary upload: the ingest workflow lands it, scans it (virus scanning is always on),
  sniffs `eml`, and the archive step expands the attachments (ADR-0032). Each attachment is scanned, sniffed and
  parsed like an uploaded file, and gets the same SHA-256 duplicate check.
- **No contract change.** The Ingestion Manifest's channel enum has no `email` value, and the manifest stays
  `FILE`: the file *is* a file, and the upload row keeps how it arrived. Adding a manifest channel would need a
  contract version bump and buys nothing yet.
- `upload_source_created_idx (source_id, created_at DESC)` serves the hourly count.

### 5. Two receivers, one delivery path (plan D7)
`deliver(offer, write, control)` is shared: ask control-api, write where it says, report back.

- **`smtp` mode (dev, CI; compose service `mail-in` on 127.0.0.1:2525).** An aiosmtpd server that never relays.
  - It advertises `SIZE` and takes at most 100 recipients.
  - It answers per message: `250` if any recipient was accepted, `550 5.1.1` if none is ours, `550 5.7.1 (<reason>)`
    for another refusal, `451` when control-api or the object store is unavailable (the sender tries again later).
  - The message ID is the SHA-256 of the message as received. A sending server's retry carries the same bytes (its
    own `Received` headers are added before it sends), so it finishes the first attempt's upload instead of making
    a second one.
  - Mailpit stays the sink for *outgoing* mail. Using it for incoming mail would accept everything, so refusals
    could not be tested at SMTP level.
- **`ses` mode (production).** An SES receipt rule stores each message in S3 and publishes a `Received` notification
  (directly or wrapped by SNS) to SQS. The poller long-polls SQS and for each notification:
  - sends control-api SES's message ID and verdicts;
  - copies SES's object to each staging key (server-side copy, metadata replaced), then reports it;
  - deletes SES's object and the SQS message.
  - SQS delivers at least once, and SES's message ID makes redelivery idempotent. A failed attempt stays in the queue
    until its visibility timeout ends. A notification that cannot be read, or whose object is already gone, is
    dropped.
- **Settings are checked before any client exists.** The process exits if the key is missing, or if `ses` mode has
  no queue URL. Header parsing reads at most 256 KiB of the header block, with the `compat32` policy, and decodes
  RFC 2047 subjects.

### 6. S-05
The upload centre shows an "E-mail in" card above the drop zone:
- the address with a copy button;
- who may send, with the allowlist editor (add, remove);
- the last message received, and the last refusal with its reason in plain words and the total count;
- "New address" (with a confirmation: the old address stops at once), and "Turn off" / "Turn on".

Read-only roles see the address and the activity only. In the upload list, e-mailed files are marked "Sent by
e-mail".

## Consequences
- An organisation can forward attachments and see them parsed like uploads, with no new parsing code.
- Spoofed mail is refused in staging and production. In dev, without verdicts, anyone who knows the address and
  writes a member's address in `From` gets in. That is acceptable on a local domain that receives no internet mail.
- A message sent to two organisations' addresses is stored once for each. Each organisation owns its copy.
- Abuse is bounded by the size cap and the hourly cap. Refused mail costs no storage.
- An adapter that crashes between `accept` and `received` leaves an upload in `uploading`. A retry with the same
  message ID finishes it. If the message never comes back, the existing sweeper (`ingest.sweep_stale_uploads`)
  expires the upload after `wheels.abandoned_upload_hours`, as it does for an abandoned browser transfer, and
  removes anything written to its staging key.

## Not done here
- The SES receipt rule, S3 bucket, SQS queue, MX records and IAM role: infrastructure as code before staging (P9),
  with the real domain (P1-Q2).
- Per-sender quotas, and replying to the sender with a summary: not in Phase 1 scope.
- DKIM alone (without DMARC) does not prove `From`, because DKIM can sign for any domain. It is recorded and not
  used.

## Alternatives considered
- **Polling Mailpit's API in dev:** accepts everything, so the refusal paths would be untested (plan D7).
- **One upload per attachment, split in the adapter:** duplicates the archive step's limits and scanning, and loses
  the message as received.
- **The adapter checks senders itself:** it would need the database or a copy of the members, and the rules would
  live in two places.
- **Recipient checks at `RCPT` time:** saves a little bandwidth, but control-api would be asked once per recipient
  and could not decide on the sender, which is only known after `DATA`.
