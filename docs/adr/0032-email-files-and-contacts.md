# ADR-0032: E-mail files, contacts and calendars
- Status: Accepted (P1-T7c)
- Date: 2026-12-06
- Spec references: §5.7 ("Email | .eml .msg .mbox .pst .ost | messages + attachments"; "Contacts / calendar | .vcf
  .ics | 1 table"; "never silently dropped"), §8.6 ("Message bodies and email content: off by default; opt-in per
  source"), plan D8 (values as received); ADR-0013 (sandbox), ADR-0024 (archives), ADR-0031 (handover)

## Context
Customers export mail to send us the files in it: an invoice forwarded as `.eml`, a mailbox as `.mbox`, an Outlook
message (`.msg`) or a whole Outlook data file (`.pst`, or `.ost` for an offline copy). The tables are usually in the
attachments: a CSV, a workbook, a PDF bill. The messages themselves are useful too (who sent what, when), but their
bodies are personal data the spec keeps off by default (§8.6).

Contact cards (`.vcf`, vCard 2.1, 3.0 and 4.0) and calendars (`.ics`, iCalendar) are plain text in "content lines"
(`NAME;PARAM=value:value`) inside `BEGIN:`/`END:` blocks, which can nest: an event in its calendar, an alarm in its
event.

## Decision
### 1. An e-mail file is a container
- `eml`, `msg`, `mbox` and `pst` (an `.ost` sniffs as `pst`: same signature) join the archive formats
  (`formats.archive.CONTAINER_FORMATS`). The router sends them to the archive step (`ingest.archive`, ADR-0024), the
  sandbox expands them (op `expand`) and their attachments come back as members. Each member is hashed, scanned,
  sniffed, routed and parsed like a received file, under the same panel limits (depth, entries, bytes, ratio). This is
  "attachments re-enter the pipeline".
- What becomes a member:
  - every MIME part with a file name or an `attachment` disposition;
  - every attached e-mail (`message/rfc822`), written out as an `.eml` and expanded in turn.
- Inline text and HTML bodies are not members.
- Member names:
  - in a single message, the attachment's own name;
  - in a mailbox, `message 12/invoice.pdf`;
  - an unnamed part is `attachment 2`, with an extension from its content type (Python's own table, so names do not
    depend on the machine).
- An Outlook item attached to an Outlook item cannot be written out as a file. It is refused (`UNSUPPORTED_FORMAT`)
  and counted, never dropped.
- Documents and images among the attachments go to the parse-docs queue like any archive member (ADR-0031).

### 2. Messages: headers only
- An `.eml`, `.msg` or `.mbox` also gives a **`messages`** table (parser `email/1`): one row per message, located
  `message=12`.
- Its columns: `message_id`, `date`, `from`, `sender`, `reply_to`, `to`, `cc`, `bcc`, `subject`, `in_reply_to`,
  `references`, `attachments` (how many) and `attachment_names` (one per line).
- Values are as received (plan D8). Encoded words (`=?utf-8?b?…?=`) are decoded and folded lines unfolded. Raw 8-bit
  headers are read as UTF-8 (RFC 6532). A header given twice keeps both values, one per line.
- **Message bodies are not read** (§8.6). The per-source opt-in the spec allows is open question P1-Q7.
- **The received file's own table comes first in the batch.** It is parsed after the tree is expanded and clean, and
  before the members. It has no `archive_member`; the parse report's archive section gains
  `root: {format, parser, datasets, reason}`.
  - The manifest checks that the root's count is exactly the number of datasets without a member; any other
    archive dataset without one is still refused.
  - The handover state (ADR-0031) carries the `root` section to the parse-docs worker's final report.
- **A member that is an e-mail file** (an attached `.eml`, a PST folder's mailbox) gives its messages table too. It is
  parsed with the other members, and the member stays `archive` with its dataset count.
- A PST has no table of its own: its folders' mailboxes do.

### 3. Outlook files
- **`.msg`** is read with `olefile` (BSD; already used for sniffing), not `extract-msg` (GPL-3), so the sandbox image
  ships no GPL Python code.
  - Headers come from the message's transport headers (`PR_TRANSPORT_MESSAGE_HEADERS`) when it kept them.
  - Otherwise they come from its MAPI properties: subject, sender name and address, the display `To`/`Cc`/`Bcc`, and
    the message ID. The submit time is shown as ISO 8601 UTC, because a MAPI time has no "as written" form.
  - Attachments are the `__attach_version1.0_#…` storages.
- **`.pst` / `.ost`** are read with `readpst` from libpst (Debian `pst-utils`, GPL). Like `bsdtar` and mdbtools, it
  runs as a separate program and nothing links against it.
  - Run as `readpst -q -r -b -8 -cv`: one directory per folder, each with an `mbox` file; contacts as vCards;
    calendars as iCalendar; no RTF copies of bodies; UTF-8.
  - Those files are the members (`Inbox/mbox`, `Contacts/contacts`), read in turn.
  - Items Outlook keeps as deleted (`-D`) are left out: whoever deleted them meant them gone.
  - The job's rlimits (memory, CPU, file size) apply to readpst. Its output is counted against the archive limits as
    it is copied, and each file is removed once copied, so the disk holds it once.
  - A readpst that fails and writes nothing makes the file `CORRUPT_FILE`. A partial read keeps what it wrote. A
    sandbox without readpst refuses PSTs (`UNSUPPORTED_FORMAT`).

### 4. Contacts and calendars: our own content-line reader
- Parser `contacts/1` (formats `vcard`, `icalendar`) reads content lines itself, instead of using `vobject` or
  `icalendar` as the spec table suggests.
  - Those libraries either stop at the first malformed line, which loses the whole file, or turn values into dates
    and objects. Both break "never silently dropped" and plan D8.
  - The reader is about 150 lines of standard-library code.
- **Tables.** Every block is a row of the table its kind names: `contacts` (`VCARD`), `calendars`, `events`, `tasks`,
  `journal entries`, `free/busy`, `time zones` with `standard time` and `daylight time`, `alarms`. Another kind is
  named after itself, in lowercase.
- **Nested blocks.** A block inside another names its parent's row in `_parent_row`. It goes to a table per place in
  the tree: an alarm in an event and an alarm in a task are `alarms` and `alarms (2)`, each linked to its own parent.
  - A vCard file is one table, as the spec says.
  - A calendar is one table per kind of block. Flattening alarms and time zones into the events would lose them; the
    events table is the spec's "1 table" and the others are its linked child tables.
- **Columns.** One per property, in lowercase, in the order first seen. A property given more than once (two phone
  numbers, many attendees) keeps every value, one per line.
- **Values** are as received, with their parameters in front: `[TYPE=work,voice] +91 80 1234 5678`,
  `[TZID=Asia/Kolkata] 20261205T100000`.
  - What only says how a value is written is applied, not kept: unfolding, text escapes, vCard 2.1 quoted-printable
    with its charset.
  - Binary values (a contact's photo) stay as written.
- **Nothing is dropped.**
  - A line outside every block, an `END` that closes nothing, and a line that is not a content line go to
    `quarantined rows` with the reason, and are counted.
  - A block the file never closes is kept, with a warning.
  - Nesting is capped at 16 levels (`STRUCTURE_TOO_COMPLEX`).
- Rows locate as `line=17`, their `BEGIN` line.

## Consequences
- An e-mailed invoice gives its attachment's tables plus one row of headers. A mailbox gives every message's headers
  and every attachment. The upload centre labels the parsers "E-mail" and "Contacts / calendar", and shows rows as
  "Message 12".
- The sandbox image and CI install `pst-utils`. There is no PST writer to make test samples: the PST tests use a
  stand-in readpst, and a real Outlook PST is wanted for the corpus.
- Message bodies stay out of Bronze until P1-Q7 is decided. Headers and contact cards still hold names, addresses and
  phone numbers (PII). They are stored like any other column, and PII classification and masking (§8.6) will cover
  them when that arrives; there is no special handling until then.
- Not done:
  - message bodies, even on opt-in (P1-Q7);
  - S/MIME and PGP-encrypted messages: the encrypted part (`smime.p7m`, …) is a member no parser reads, quarantined
    `UNSUPPORTED_FORMAT`, and the attachments inside it stay out of reach;
  - an Outlook item attached to an Outlook item;
  - TNEF (`winmail.dat`), which is sniffed as a binary and quarantined `UNSUPPORTED_FORMAT`.
