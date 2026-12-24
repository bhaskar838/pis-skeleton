# ADR-0168: A folder on the owner's computer
- Status: Accepted (P5-T5d: the agent, the acquire worker, S-07; reading printed reports follows as its second part).
  Carries out the plan's D10 for `files` and `report_spool`. Changes `CollectFiles` of ADR-0157 (in the making, so no new
  minor version) and the options of ADR-0167 §1. Builds on ADR-0147 (files as uploads), ADR-0160 §7 (a job per sync),
  ADR-0161 (the agent) and ADR-0164 (machines as sources)
- Date: 2026-12-24
- Spec references: §5.6.2 (`files`, `report_spool`), §5.6.3, §5.9 (S-07)

## Context
Much old software has no API, no database a stranger can sign in to and no TallyPrime beside it. What it has is a folder:
its exports land there, its own data files live there (FoxPro, Access, SQLite), or it prints and the "printer" is a file.
Today the owner uploads those by hand, and forgets.

Three things make a folder harder than it looks. A file may be half-written when it is seen. A folder has no cursor: DCS
cannot tell the machine what is new. And a folder holds more than data: other people's documents, half-downloads, a
customer's name in a file name.

## Decision

### 1. What the owner chooses, on the machine
One form for each of the two kinds: a folder of files, and a folder of printed reports. They differ in their words and in
the kinds of file they begin with. The folder's place stays on the machine; DCS knows the label the owner gave it.
- The folder, whether the folders inside it are read too (no, unless they say so) and which kinds of file, by how they
  end. A whole disk and the agent's own folders are refused; those inside a chosen folder are passed over.
- On Windows a share (`\\server\share`) takes a user name and a password, sealed in the vault: the service's own account
  is nobody in the office's network. On Linux whoever mounts the share signs in.
- A link is not followed, for it leads out of what the owner chose. Hidden files, locks, half-downloads and programs are
  never sent, whatever kinds are named.

Nothing in the folder is ever changed, moved or deleted.

### 2. What is sent, and when it counts
A sync is one job: *what has changed since the last job whose files you kept?*
- **Whole.** A file goes when its size and time have held still for 20 seconds, and is read twice: once for its checksum
  and once into the job. When the two differ, or the file changed in between, it waits for the next sync
  (`still_changing`). A program that writes a database file in place does not change the folder's list until it closes
  it, so such a file is asked itself.
- **Once.** The machine keeps a ledger, sealed: each file's size, time and checksum, and the job that sent it. The same
  bytes under another name are not sent again.
- **Kept.** The ledger counts a file as sent only when DCS says that it kept that job (`last_kept_job_id`). A job whose
  answer was lost, or whose workflow failed after it, is sent again. A lost ledger costs traffic and nothing else: DCS
  knows a file it has by its bytes, and does not read it twice.
- **In parts.** At most `wheels.folder_files_per_sync` files (500) and the panel's bytes in one job, the oldest first, so
  that the newest reaches DCS last. What is left comes with the next sync, and the run says so.
- A FoxPro table and its memo file go together, or neither does, and reach the parser as one ZIP.

A folder that cannot be opened fails the sync, with the reason. One file that cannot be read does not: the rest is sent,
and the sync is partial.

### 3. In DCS
Each file becomes an upload under its own name (channel `bridge`), and everything after that is the file pipeline's: the
virus scan, sniffing, the parsers, the mapping. DCS is told neither the folder nor which folder inside it a file was in,
and the agent's log has no file names.

The largest file asked for is the upload limit, less what packing two files adds. The run keeps what the machine said it
left (`stats.bridge.left`), and `GET /v1/runs/{id}` gives it as `bridge`: seen before, still being written, too large.

### 4. A source of a folder
As a Tally company's (ADR-0164): `POST /v1/sources`, channel `bridge`, the machine and the resource. It has no settings of
its own. One source reads a folder; a second is refused (`folder-already-read`), and the list of a machine's resources
says which source reads each. Pointing the source at another folder, on another machine too, asks for every file there
once: a computer that is replaced is a normal thing.

**Hourly** (`wheels.folder_sync_minutes`), in office hours too: a look at a folder costs it little, and what is in it was
written there because somebody works. A computer that is off at night must not make noise of that:
- a scheduled sync that finds its machine offline or paused makes no run, where a nightly one (Tally) waits for it;
- a source on a computer is stale by the day, never sooner, whatever its interval.

### 5. In the plan
A tool that DCS reads by its exports, on the owner's premises, gains DCS Bridge as another way, "A folder on your
computer". Files stay the first: an owner with one export a year should not install a program.

### 6. The contract
`CollectFiles` gains `last_kept_job_id` and `max_bytes`; the protocol is in the making until this phase's gate, so its
version stays. No field names a folder, a pattern or a path: DCS cannot ask for a file, only for the owner's folder.

## Consequences
- Two uploads that differ in a byte are two files: software that prints the time into a report sends it anew each time it
  prints. The loader updates rows by their keys, so it costs reading and no duplicates.
- A file that is deleted from the folder stays in DCS. A folder says nothing about why something left it.
- A printed report (`.prn`, `.txt`) arrives, and what cannot be read as a table waits in the person's review as any
  upload does, until the parser of printed reports (this task's second part).
- Checked on Linux with a real agent and relay (`tests/bridge/test_folder_core.py`); the share sign-in and files another
  program holds open are Windows' own, checked by CI's Windows job where they can be without a server.

## Alternatives considered
- **Watching the folder** (inotify, `ReadDirectoryChangesW`): it does not work over a share, loses events when its buffer
  overflows, and a look is needed after every restart anyway. A look an hour finds the same files.
- **DCS keeps the list of files and compares:** the names and sizes of everything in the folder would travel each hour,
  and DCS would know what it was not sent.
- **Moving a file to a "sent" folder:** the usual way, and it breaks the software that wrote it.
- **Volume shadow copies for files in use:** they need administrator's rights and Windows' own service. The next hour's
  look finds most files closed.
- **Trusting a file's time alone:** copying a folder keeps the times, and some programs set them back.
