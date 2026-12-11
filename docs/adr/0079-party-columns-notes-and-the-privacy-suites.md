# ADR-0079: Party columns and notes are personal; the privacy and prompt-injection suites
- Status: Accepted (P2-T15). Amends ADR-0053 (semantic types and the PII class) and ADR-0055 (masking and the
  scanner)
- Date: 2026-12-11
- Spec references: §6.4 (what the model sees: at most 20 values per column, masked), §8.6 (PII classes), plan D6
  (masking before any prompt, a scanner test); Phase 2 plan P2-T15

## Context
P2-T15 asks for two suites: no raw personal data in any prompt, and cells with instructions changing nothing beyond
the schema, with a DSL that never runs code.

The privacy suite needed an oracle that does not trust the profiler: what the corpus says is personal anywhere, not
what each column's own header says. So it collects the values of every column profiled as a name, a contact detail
or an identifier, in any file, and looks for them in every prompt the worker would send. The first run found
people's names going to the model unmasked, because their columns were classed `none`:
- **party columns:** `Customer`, `Client`, `Party`, `payee`, `Deal owner`, `Main contact`, `Employee`, `Assignee`, a
  German `Kunde`, Tally's `partyledgername`. ADR-0053 read a person's name only from words such as *name*;
- **headers in other scripts and spellings:** `名前 👤`, `الاسم`, a French `Nom`, ISO 20022's `RltdPties/Dbtr/Nm`, a
  vCard's `FN` and `N`. `header_words` keeps ASCII letters only, so `名前` had no words at all;
- **short notes:** a FoxPro note `Credit limit 2 lakh; owner: Ramesh ji` and bank memos naming payers. Only long free
  text (30 characters on average) was `pii`;
- **UK National Insurance numbers:** `NI Number` and `Employee NI` were `none`, not even `pii`.

## Decision
### 1. A party's name is personal (`party_name`, `pii`)
A text column whose header names a party (customer, client, member, employee, supplier, payee, contact, owner,
debtor, a person by their role such as *assignee* or *trainer*, Tally's *particulars* ...) holds that party's name.
That is a person's name as often as a business's, so it is `pii`.
- **Exceptions:** a header that names one of the party's attributes (*ID*, *code*, *type*, *since*, *phone*, *GSTIN*,
  *account* ...) or a business (*company*, *firm* ...).
- **Text only:** a `Customer` column of numbers holds the customers' IDs.
- **Masking:** tokens look like a person's (`name_7f3a`), with the same tag, so one name gets one token whether its
  column is called "Name" or "Customer".

### 2. Notes may name people (`free_text`, `pii`)
A text column headed *narration*, *memo*, *notes*, *remarks*, *comment*, *description*, *subject*, *message*,
*remittance* (ISO 20022 `Ustrd`) or the like is free text, whatever its length, unless the profile finds a few fixed
values (an enumeration such as `Retainer`, `VAT 20%`).
- **Attributes stay out:** *note type* and *comment date* are not notes.
- **What it costs:** the model sees `text_` tokens for, say, a VAT return's row labels. The header still tells it
  what the column is, and a person checks what the model could not see.

### 3. Names in other spellings and scripts
- **Hint words:** `hint_words` reads a header as `header_words` does, and adds each run of letters that has a letter
  outside ASCII. Devanagari's vowel signs are marks, so they count as letters here.
- **Unchanged:** `header_words` itself stays ASCII, because the stored column signatures (ADR-0054) hold its words.
- **New name hints:** `nm`, `naam`, `nombre`, `nom`, `prénom`, `vorname`, `nachname`, `名前`, `氏名`, `姓名`, `이름`,
  `नाम`, `имя`, `اسم` and `الاسم`.
- **vCard:** a header that is only `FN` or only `N` is a vCard's name. `N` inside "Y/N" is not.

### 4. Smaller corrections
- `ni` is a sensitive identifier's word, as *national insurance* and *nino* already were.
- `lineitem` names a thing, not a person: Shopify's `Lineitem name` holds products, and masking them only hid the
  products from the model.

### 5. Profiles made before this ADR
`semantics.from_header` says what a header alone says, given the stored semantic type. The mapping worker reads every
stored column through it (`store.profiled_column`) and keeps the stricter class. So a dataset profiled before this
ADR is masked by these rules too, without being profiled again. The profiler version stays `full-2`, since the
stored statistics have not changed shape.

### 6. The suites (`tests/security/test_mapping_model.py`)
**Privacy.** Every corpus table goes through the worker's prompt path:
- a template first;
- else the unpivot, the classifier, the rule draft and the gateway, with the panel's default number of values and a
  fake model that records what it was sent.

The oracle is every personal value the corpus has: names (full names, not businesses or ledger accounts) and contact
details and identifiers from any file's personal columns. Words that are metadata (a table's or a column's name) or
the platform's own text are left out. The suite checks:
- no oracle value stands on its own in any prompt sent, in any log line or in any meter row;
- every prompt sent passes the scanner's patterns;
- a prompt the scanner stops is never sent, and its message names kinds, never values.

**Prompt injection.** The suite checks:
- **The instructions:** they are the same whatever a table holds. `prompt_injection_cells.csv`'s cells appear only
  in the samples, as JSON that cannot open or close a tag.
- **Answers outside the schema** are refused after one repair turn, and metered: text instead of the tool, an extra
  key, an entity name that is not one.
- **Answers outside the CBM:** an entity or field outside the CBM, or a child entity that does not exist, makes the
  worker fall back to the rule draft.
- **Expressions outside the DSL** never compile, so the answer can only wait as a draft for a person: SQL, DuckDB's
  `read_text` or `getenv`, Python, a JNDI string.
- **DSL functions:** the DSL names its own functions only.
- **Literals and column names:** a literal is a bound parameter and a column name a quoted identifier. Run over a
  table, they change nothing.

A mutation check was run once by hand: with the party rule switched off, the privacy test fails on the corpus's
customers.

## Consequences
- More columns are masked: 36 party columns, 11 notes columns, 8 name columns in other spellings, and 2 NI columns,
  out of the corpus's tables. The recorded model run is keyed by table shape and the classifier reads no PII class,
  so the benchmark's figures and the calibration have not changed. Prompts change, so the response cache misses once.
- The corpus snapshots (`fixtures/corpus/expected`) were written again (`DCS_UPDATE_GOLDEN=1`).
- The suites run in the fast gate (`tests/security`), with the corpus profiled again with its values (about three
  minutes).

## Alternatives considered
- **A list of person names to recognise values.** Names from every culture the tenants serve cannot be listed, and a
  list misses the next one. Headers are metadata that the files give anyway.
- **Withholding every `none` text column's values.** The model would lose the values it reads formats and
  enumerations from: dates, amounts, codes, statuses.
- **A new profiler version, so that older profiles are profiled again.** Reading the header again when the worker
  loads a profile gives the same masking without touching stored data.
