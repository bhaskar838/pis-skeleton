# ADR-0179: Access files and ODBC data sources at the Bridge
- Status: Accepted (P5-T5c1). Builds on ADR-0177 (the agent reads databases), ADR-0161 (the agent) and ADR-0169 (what
  may start a program). DCS's side of it is ADR-0180; Linux, and what real drivers corrected in §5, ADR-0189
- Date: 2026-12-25
- Spec references: §5.8 (databases), §5.9 (Bridge adapters: `odbc`); Phase 5 plan D6, D10

## Context
Much small software keeps its data in a Microsoft Access file, and much old software in a database that only its own
ODBC driver reads: FoxPro, Sybase, Informix, IBM i. An ODBC driver is a library that somebody installed on that
computer, from any vendor and any decade. It is loaded into the program that uses it. It can hang or crash that program,
and it must have as many bits as the program: the driver for Access that every Windows has, and most of the old ones,
have 32. The agent has 64.

## Decision

### 1. A driver never runs in the agent
It runs in a process of its own, a **helper**, one for each time a source is opened. The two speak over the helper's
input and output (`internal/odbc`): sign in, what tables are there, run this statement with these values, the rows. The
helper decides nothing. Where the driver hangs, the agent ends the helper 30 seconds after the statement's own limit;
where it crashes, the job ends as `SOURCE_ERROR` and the agent goes on. A helper ends when its input closes, and on
Windows it dies with the agent.

**Two helpers.** For drivers of 64 bits it is the agent's own program, started again with the verb `odbc`. For those of
32 bits it is a small program (`cmd/dcs-bridge-odbc`) that the agent for Windows **carries inside itself**
(`scripts/go.sh agent` builds both, with the tag `odbc32`). So one signature covers both, a release cannot have the
wrong helper, and updates (ADR-0169) stay one file. The agent writes the helper into its own folder, and compares it
with what it carries before every start.

**Who starts it:** `internal/update/start.go`, the one file that may start a program (ADR-0169). What it starts is still
DCS's own and signed: the agent itself or the program inside it. Nothing that DCS sends becomes a name or an argument.

### 2. The driver manager, called directly
Windows' `odbc32.dll`, loaded from the system's folder and called without cgo, in one package that only a Windows build
has whole. Linux has no driver manager of its own; there the adapter is not offered yet.

### 3. What an owner can allow
- **An Access file**, by its full name, with its password if it has one. The agent tries Office's driver in 64 bits, the
  same in 32, and Windows' own (32 bits, `.mdb` only). A business therefore needs to install nothing for an `.mdb` file.
  An `.accdb` file needs Office or Microsoft's free *Access Database Engine 2016 Redistributable*, and the page says so.
- **A data source** from the list of this computer's *System DSNs*, of 64 and of 32 bits. The page has no field for a
  connection string: it would hold a driver's name, a path or a program of the owner's choosing or somebody else's.

A file on another computer (`\\server\...`) is refused: the service has no account there, and Access locks files over a
network in ways that disturb those who work in them. The words say what to do instead: install the Bridge on that
computer, or let it watch the folder (ADR-0168).

### 4. The same reading as any database
The adapter is the one of ADR-0177 with another session: pages of a key's order, the same limits, rests between pages,
the same refusals. An ODBC driver says what it is, and four things follow from it:
- **How many rows:** there is no word for it that every database knows. Access and SQL Server get `TOP`; for the others
  the driver is told and the helper stops after so many. A database that sorts the whole table for each page is slow,
  not wrong.
- **Quoting:** the driver says with which letter. Where it says none, tables and columns whose names would need it are
  left out and counted.
- **Values:** bound with the column's own type, as text; dates, times and floating-point numbers in ODBC's form of them,
  since Office's driver refuses their words. The agent's own numbers are written into the statement, for several drivers
  refuse a value there.
- **Read only:** the connection is asked to be (`SQL_MODE_READ_ONLY`, and `ReadOnly=1` for Access), and nothing is
  committed. A driver need not keep to that. What keeps a source unchanged is that only `SELECT` is written, from names
  the driver itself gave.

### 5. Keys that a driver does not know
Access' drivers say that a table has no primary key and that any column may be empty, whatever is true. Without a key a
table is read whole every time, and a large one not at all. So where a driver knows of no keys, the agent looks at the
unique indexes, the one called `PrimaryKey` first (Access' own name for it) and then the shortest, and takes the first
in which no row lacks a value. It is asked of the data at every read, so a table that changes is found out: the job then
ends as `KEY_NOT_UNIQUE`, and nothing is lost.

### 6. A page that gets nowhere
A driver that ignores a condition would give the same page for ever. For every engine, a page that ends where the last
one did ends the job as `SOURCE_ERROR`.

## Alternatives considered
- **Load the driver into the agent:** no second process, and one bad driver stops every source of that computer.
- **The helper as a second file of a release:** a second hash and signature in the manifest, in the relay's offer and in
  the updater, for a file that is only ever right beside its own agent.
- **A 32-bit agent for everybody:** it would read Access everywhere, but not with the 64-bit drivers that come with
  today's Office, and SQLite and TLS in 2 GiB of memory.
- **Read the Access file's bytes ourselves**, as DCS does with an uploaded one: the file is open and being written while
  its software runs, and only the driver knows its locks. A file that is closed can go through a watched folder.
- **Upload the whole Access file every time:** right for small files (ADR-0168 does it); an `.mdb` grows to 2 GiB.

## Tests
- `internal/odbc`: the conversation, a driver that crashes, hangs, says too much or is of another version.
- `internal/database/odbc_test.go`, on every system: a stand-in that answers as a driver would, over SQLite: keys
  guessed, names that cannot be quoted, limits, each error.
- `internal/database/odbc_windows_test.go`, on Windows with its real drivers: `testdata/shop.mdb` (made by `make.ps1`)
  row by row; each kind of cursor; tables without a key; a password; the corpus' own Access files. CI's Windows job has
  the 32-bit driver; Office's was run on a developer's computer.
- `internal/update`: the helper unpacked, put right again when it was changed, and ended.

## Consequences
- An agent for Windows is built with `scripts/go.sh agent`; one built with plain `go build` has no 32-bit helper and
  says `DRIVER_MISSING` for those sources. A table of 43,000 rows is read in under two seconds by either helper.
- A user's own data source (*User DSN*) is not seen: the service is another user. The page's words say *System DSN*.
- A new release's helper replaces the old at its first use. Antivirus software sees a program written by a service; it
  is signed with the agent's own certificate when the installers are (P5-T6a).
- Other drivers than Access' are read by the rules of ODBC and have not been tried on real ones;
  `docs/OPEN_QUESTIONS.md` P5-Q15.
