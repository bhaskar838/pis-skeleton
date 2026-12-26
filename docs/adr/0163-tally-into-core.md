# ADR-0163: Tally into core
- Status: Accepted (P5-T7b). Builds on ADR-0026 (Tally's exports as tables), ADR-0067 (mapping templates), ADR-0119 and
  ADR-0120 (a stream's name, key and carried mapping), ADR-0155 (a source's own key), ADR-0160 (jobs over the Bridge) and
  ADR-0162 (what the agent reads)
- Date: 2026-12-24
- Spec references: §5.7 (accounting exports), §5.9 (Bridge adapters), §6.3 (finance), §6.6 (mapping); Phase 5 plan D9

## Context
The Bridge brings what Tally exports, a report per kind of master and one per month (ADR-0162). Phase 1 reads such a file
when its owner uploads one. It gives a table per kind, but nothing that says which row is which from file to file: a person
who uploads a day book twice has two datasets, and the lines of a voucher are told apart by nothing at all. A company that
is read every day needs more: the same voucher must be the same record tomorrow, the mapping must go on by itself, and a
question must not be put to a person about data that says what it is.

## Decision

### 1. One read of a company is one file
What a job brought becomes one ZIP, `tally-bundle`: `mimetype` first (stored, as in EPUB and ODF, so that `sniff` knows it by
its first bytes), then `masters-<kind>.xml` and `vouchers-<first day>.xml`, each as Tally sent it. The acquire worker makes it
(`BridgeBundle`, ADR-0160 §7) with fixed times, so the same answer makes the same bytes. It then goes the way of every file:
staging, the virus scan, the sandbox, Bronze, the registry. Nothing about it is trusted because DCS made it: names, number of
members and how far it unpacks are limited (400 times past the first 64 MiB; Tally's XML packs 20 to 70 times).

The parser reads all members as one export, in the order of their names. So `vouchers` is one table whatever months came.

### 2. Every row has a key, and every table one name
- An object's `_key` is Tally's `GUID`, or its name when the export has none: Tally keeps names unique by kind.
- A list item's is its owner's key, the list and its place: `<guid>/ledgerentries/2`, with `_parent_key` its owner's.
  `ALLLEDGERENTRIES` and `LEDGERENTRIES` count as one list, since the same voucher is written either way by its view.
- A table's dataset is named after it and never numbered (`vouchers-ledger_entries`), as an API's streams are.
- The manifest names `_key` as the key, which the registry and the mapping step already believe (ADR-0155).

A place is not an identity: a line put in between moves those after it. The voucher still has the right lines with the right
amounts, because all of them come again. A line taken away at the end stays in core (P5-Q12).

### 3. What a ledger is
A ledger hangs from a group, often one the business made (*Hotels* under *Sundry Debtors*). What it is follows from the
nearest of Tally's own 28 groups above it, which `_group` names in English whatever the business renamed it to
(`RESERVEDNAME`). It needs the groups of the same read. If Tally could not give them, the reader leaves the ledgers of that
read out, and asks for all of it again: read alone, every customer of the business would stop being one. If Tally says there are
none, the ledgers come, since they are then under Tally's own groups. (At first they were left out then too, and the sync said
that all was well: found by Phase 5's journey.)

### 4. Templates (`dcs_cbm/templates/tally.py`)
| Template | Maps to |
|---|---|
| `tally_vouchers@1` | as before (ADR-0067) |
| `tally_ledger_entries@3` | `journal_line`. **The amount's sign says the side:** a debit is negative in Tally. Versions 1 and 2 went by `ISDEEMEDPOSITIVE`, which says where the line was typed: a discount on the credit side of a sale is a debit, and they read it as a credit. An amount in another currency (`-$ 500.00 @ 82.50/$ = -41250.00`) is read in the books' |
| `tally_ledgers@1` | `ledger_account` with its kind by `_group`, and for customers and vendors a `party` with address and GSTIN. The opening balance's sign is turned: the CBM's is debit positive |
| `tally_ledger_list@1` | the same for a file somebody exported, which has no `_group`: by the group it hangs from |
| `tally_stock_items@1` | `product`, and the `inventory_item` the business counts it as |
| `tally_godowns@1` | `location` |

**`Template.when`** is new: a child that a record makes because of what it is (a party, for a ledger under *Sundry Debtors*)
and not because a column is filled. The matcher makes each of the child's fields null for the other records, and the loader
makes no child of a row without any.

**Kept, and nobody asked.** Groups, units, stock groups, voucher types, cost centres (mapped since ADR-0165) and the allocations under a voucher come
along with every read. They have no template, and Tally says what they are, so neither the model nor a person is asked: the
mapping step answers `KEPT`, and they stay in Bronze. This holds only for rows with a key, that is, over the Bridge. A file
somebody uploads is still shown to them.

### 5. The next read goes on by itself
A stream of the Bridge carries its mapping as an API's does (`carry.STREAMED`). Tables with numbers in their names (a file
that came over the Bridge without names of its own) are not carried: `t001` of two files may be two things.

### 6. What is asked, and when (`acquire_worker/tally.py`)
Tally has no list of what changed, only two numbers per company that grow with every change (ADR-0162 §3).

| Read | Days | Not at all while |
|---|---|---|
| The first | from the owner's first day (three financial years) to the end of the current one | |
| Each later one | the last `wheels.tally_window_days` (60) | the numbers are those of the last read |
| Every `wheels.tally_whole_days` (7) days | the current and the previous financial year | the numbers are those of the last such read |

All masters come with each. The third row is for the voucher that was dated back, or changed long after its day. What an
answer lacked (`PARTIAL`: Tally could not export a month) is asked for again next time, and so is what lies before the first
day once the owner sets an earlier one. The numbers do not count as read until it has come.
`wheels.tally_months_per_export` (1) says how many months one report holds: more is faster, and holds Tally up for longer.

## Alternatives considered
- **A dataset per month:** each would be mapped, profiled and counted by itself, and a voucher moved to another month would
  be in two.
- **The agent makes the keys and one file:** then every rule about Tally's data would be on machines DCS cannot update at
  once, and the bytes would no longer be Tally's (ADR-0162 §1).
- **A hash of a line's values as its key** (what a file still gets): a corrected line would be a new one, beside the old.
- **Sales vouchers as invoices, receipts as payments:** P2-Q9, unchanged. It needs a target per voucher type.

## Tests
- `services/parse_worker/tests/test_tally_bundle.py`: names, keys and groups over months, views and encodings; every limit.
- `packages/py/dcs_cbm/tests/test_templates.py`, `services/mapping_worker/tests/test_templated.py`: each template on Tally's
  own shapes, `when`, and what is kept. The mapping benchmark: Tally's ledger list is now mapped without review (field F1
  0.775 to 0.778, seven shapes by a template, none wrong).
- `services/acquire_worker/tests/test_tally.py`: which days are asked for, over a year of syncs, partial answers and changed
  settings.
- `tests/bridge/test_tally_core.py` (integration): the real agent, relay and workers. Two companies of one business, April 2022
  to today, reach core with no one's help and in balance to the paisa, though their vouchers have the same GUIDs. A corrected
  voucher is corrected in core, and a company nobody touched is not read.

## Consequences
- A line's voucher and ledger, and a voucher's party, are not linked yet: a mapping writes references only to what it creates
  (P5-Q10, which this makes more pressing). Their names and keys are in `attributes` and Bronze. *A mapping can refer to
  another table's records since ADR-0193; Tally's templates do not yet: P5-Q18.*
- A voucher deleted in Tally stays in core (P5-Q12), as a deleted record of an API does (P4-Q5).
- TallyPrime 3 and later write addresses and GST registrations in lists with dates. They are in Bronze as tables of their own,
  not in the party's address yet: they too need a link from one table to another.
- Everything here follows Tally's documentation and samples; a real TallyPrime is still to be checked (P5-Q3).
