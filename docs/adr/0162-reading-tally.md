# ADR-0162: Reading Tally
- Status: Accepted (P5-T5a). Builds on ADR-0026 (Tally exports as files), ADR-0157 (`ListTallyCompanies`, `ExportTally`),
  ADR-0160 (jobs) and ADR-0161 (the agent)
- Date: 2026-12-24
- Spec references: §5.7 (accounting exports), §5.9 (Bridge adapters), §13 (the Tally simulator); Phase 5 plan D9, P5-Q3

## Context
TallyPrime and Tally.ERP 9 keep the books of most small businesses in India, on a computer in the office. They answer XML
over HTTP on port 9000 when their owner switches that on. Tally does one thing at a time: while it makes a report, the
person working in it waits. Its server has no sign-in and no encryption. It reports some mistakes as a success, and what it
answers is documented in samples rather than in a contract.

## Decision

### 1. The reports an owner would export
The adapter (`bridge_agent/internal/tally`) asks three questions, and has no way to ask another:
- **The companies that are open:** TDL's `Company` collection with `Name, GUID, BooksFrom, StartingFrom, AltMstId, AltVchId`.
- **Masters:** the report *List of Accounts*, one `ACCOUNTTYPE` at a time.
- **Vouchers:** the report *Day Book*, by calendar month (`months_per_export`, from the panel).

All as `TALLYREQUEST` *Export*, `SVEXPORTFORMAT` `$$SysName:XML`, with the company in `SVCURRENTCOMPANY`. What Tally sends
goes to DCS byte for byte, so Phase 1's parser and the Tally templates read it as they read a file the owner exported.
Nothing is ever imported: the adapter has no such request.

| What we rely on | Where it is from |
|---|---|
| The envelope, `TYPE` *Data* and *Collection*, `SVCURRENTCOMPANY`, dates such as `1-Apr-2016` with `TYPE="Date"`, `STATUS` 1 and 0, `LINEERROR`, port 9000 | Tally's [XML integration](https://help.tallysolutions.com/xml-integration/), [XML tags](https://help.tallysolutions.com/understanding-tally-xml-tags/) and [sample XML](https://help.tallysolutions.com/sample-xml/) |
| *List of Accounts* with the account type *Stock Items* | The same samples. The other kinds follow Tally's own menu names |
| `AltMstId`, `AltVchId` and `BooksFrom` on a company; UTF-16 both ways | An open-source reader in wide use, [tally-database-loader](https://github.com/dhananjay1405/tally-database-loader) (read for facts; no code of it is here) |
| What a real TallyPrime does with all of it | **Not checked yet.** The manual check of P5-Q3, before Phase 5 closes |

### 2. An answer is believed when it fits the question
The answer is read as it passes through, by a real XML reader that gets it in UTF-8, without the characters XML forbids and
Tally writes (`&#4;`). An export is kept only if:
- it is an envelope that ends, whose header does not say 0 and which has no `LINEERROR`;
- it names no other company than the one asked for;
- it holds what was asked for: vouchers of those days only, or that kind of master. A Tally that did not take the dates
  would answer with other days and call it a success: that is an error here, not a month of the wrong vouchers;
- the company is still open afterwards, under the same GUID. Tally may answer about whichever company is current.

**An export with nothing in it brings no part,** and the job still succeeds: DCS knows which months it asked for.

A company is meant by its GUID, so one that was renamed is still read. Two open companies of one name cannot be told apart
by Tally, and are not read (`SOURCE_ERROR`).

### 3. What has changed
Tally numbers every alteration, masters and vouchers apart. The company's two last numbers are read before the first
export and answered with the job. When the next job names the same two, nothing is exported (`UNCHANGED`): most syncs cost
Tally one small question. What was altered while the export ran has a higher number and is read by the next job.

### 4. Tally's owner comes first
- **One question at a time,** whatever number of jobs or resources point at one address.
- **Between two exports** Tally is left alone for as long as the last one took, ten seconds at most, and for the day when
  the office opens (`Output.Rest`, ADR-0161 §7).
- **Ten minutes without a byte** is a timeout, and nothing more is asked in that job: Tally makes the whole report before it
  sends any of it, so silence is all there is to see while it works, or when it has stopped.
- **One month that fails** (an error, or an answer that does not fit) does not lose the others: the job is `PARTIAL`, and
  says why. When Tally is gone, or the company is, the job stops there, with what it has.

### 5. Where Tally may be
On this computer, or in the office's own network (a private address, checked when the connection is made and not only when
the owner types it): what Tally says is not encrypted. No proxy, no redirect.

### 6. The simulator
`bridge_agent/internal/tallysim`, and `cmd/tally-sim` as a program: it answers the same three questions from a folder of
exports for each company, in the encoding it is asked in, one at a time, and refuses what the documentation does not have.
A file that changes moves the alteration numbers on. Tests, the demo and development use it; no installer has it. It can
only be as right as the table above, so recordings from a real TallyPrime join its files when P5-Q3's check is made.

## Alternatives considered
- **TDL collections of our own for vouchers** (`FETCH` lists, date filters): fewer bytes and Tally's own filter, but every
  field would have to be named here, and a second shape of answer mapped. It stays the way out if a Tally turns out to
  ignore the Day Book's dates.
- **Tally's ODBC driver:** a flat view without voucher lines, and a driver to install on every machine.
- **Reading Tally's data files:** undocumented, and open in Tally at the time.
- **A TDL add-on in the owner's Tally:** an installation in the program they do their books with.
- **Failing the whole job over one bad month:** three years would then hang on one voucher.

## Tests
- `internal/tally`: every kind of answer above in three encodings, against the simulator and against made-up servers; years
  cut into months; unchanged books; a company closed halfway; timeouts; two jobs at one Tally; a fuzz test over the reader.
- `tests/bridge/test_tally.py` (integration): the real agent, relay and simulator on a real Control DB. The owner allows
  Tally on the local page, DCS reads a financial year, and Phase 1's parser finds every voucher the corpus has.

## Consequences
- DCS can only read a company while it is open in Tally, and S-07 and the setup guide have to say so (P5-T8b).
- A business that leaves Tally closed at night gets its books when somebody presses *Sync now*, or when Tally is next open
  outside office hours: the reason DCS shows is `UNREACHABLE` or `COMPANY_NOT_LOADED`, each with its own words.
