# ADR-0080: Field labels and F1, the model's expressions mended, the records a row names, and look-alike traps
- Status: Accepted (P2-T14). Amends ADR-0049 (the model checked against the rules), ADR-0059 (the benchmark),
  ADR-0061 (calibration) and ADR-0066 (rule proposals)
- Date: 2026-12-11
- Spec references: §6.4 (mapping proposals), §13 (field F1 ≥ 0.85 before review), §14.5 (the corpus); Phase 2 plan
  P2-T14

## Context
P2-T14 asks for ground truth per column as well as per table, "trap" tables with look-alike columns, and three
targets: classification top-1 ≥ 90 %, field F1 ≥ 0.85 before review, and no wrong target accepted without review
on a trap.

Until now the benchmark scored only the target. Scoring the fields of the final specs against new labels, with
the recorded GLM 5 run (`map_fields@v3`), gave precision 0.926, recall 0.512, F1 0.659. What reached a spec was
mostly right, but half the columns did not reach one. The misses, column by column:
- **expressions that do not type:** `col(Name)` without quotes, an amount read as text for a `_minor` field, a
  date without `parse_date`. The worker kept them, so the version did not compile, or the field was lost with it;
- **columns the model left out** that the rule draft had mapped, because the answer replaced the draft whole;
- **the records a row names:** an expense's *Employee* and *Merchant*, a bill's *Vendor*. Neither the rules nor the
  model created the employee or the party, so the column mapped to nothing;
- **formats the prompt never mentioned:** `20250131`, spreadsheet day numbers, MT940's `250131`, ISO timestamps. v3
  lists fourteen of the DSL's twenty-nine functions.

## Decision
### 1. Field labels (`labels.json` version 2)
The first table of each labelled shape gets `fields`: for each column, the `entity.field` values a person would
accept, best first. A column no CBM field holds is left out, and so are references (`*_id`): the transform links
them. Each label is checked: the column exists and the field is in the CBM. The corpus has 462 labelled columns in
77 shapes, the traps included.

### 2. Field F1 over the final spec
`tests/mapping_benchmark/test_mapping_step.py` scores each shape's final spec, whatever its status, before review.
- **Precision:** a predicted field is right when a column it reads lists it.
- **Recall:** a labelled column is recalled when a field it lists reads it.
- **What counts:** the target's fields and its children's, except references and fields that read no column.

F1 has a floor, which may only rise, and `test_every_labelled_shape_has_its_fields` keeps the labels complete.

### 3. The model's expressions are checked one by one, and mended from the rules
`prompting.reconcile` now types each field of the answer against its CBM field (`dcs_dsl.check` with the dataset's
columns and `for_field`), before the version is compiled:
- **Quoting:** a column name written without quotes is quoted when it is exactly one of the dataset's columns.
- **Mending:** an expression that does not fit falls back to:
  1. the rules' expression, when it reads the column the model named, or the model named none or several;
  2. otherwise, the model's column read as the rules read a column of that field's type (`rules.value`), at most
     `MODEL_ONLY`;
  3. otherwise, the field is left out.

  Each fallback leaves a note.
- **The key:** a source key that does not type as text becomes the rules' key.
- **References only to records the mapping creates:** the compiler links `ref(<entity>)` to a record of the
  same spec, so a reference to an entity the version does not create cannot compile. Such a field is left out
  with a note, the model's or one kept from the rules (a rule draft's `ref(party)` whose child the model dropped),
  and a child that loses its last field goes too.
- **What the model left out:** a rule field that the answer leaves out stays, when no field of the answer reads
  its column. So does a rule child that has a column of its own.
- **A hostile answer stays a draft:** when any field did not fit, the version's confidence is at most
  `MODEL_ONLY`, below τ_auto, so a person sees it. ADR-0079's suite now checks that the hostile expression is not
  in the document and that the spec still compiles.

The model still never writes anything that runs: what reaches a spec is either an expression that typed or one
the rules wrote.

### 4. The records a row names (`rules.parents`)
For each reference of the target to a party, an employee, a location, a campaign or a ledger account, the rule
draft looks for the best unread text column that names it:
- **How it is scored:** the column's name against the reference's words and synonyms, and the classifier's own
  match on the parent's naming field, at least `MIN_SCORE`.
- **What it creates:** the parent, with that field: `party.name`, `employee.full_name`. The target's reference
  becomes `ref(<parent>)`.
- **One per row:** entity resolution (Phase 7, plan D7) merges the rows that name the same record. This step does
  not try to.
- **A column already read** names no parent: a bank line's *Payee* is its counterparty.
- **At most ten** children per draft.

### 5. Look-alike traps (`f_lookalikes`)
The corpus gets a sixth tenant: ten CSV files, each looking like another entity's export:
- supplier bills laid out like a sales register;
- staff expense claims with an approver column;
- a price list with no orders;
- stock movements with items and quantities like order lines;
- refunds against orders;
- people met at a trade fair (leads, with a contact list's columns);
- a budget-against-actual report (no CBM entity);
- delivery challans laid out like invoices;
- the staff phone list;
- payments to suppliers naming the bill they settle.

`tests/corpus/build.py` writes the files byte for byte, as it writes the other tenants. Their labels say what a row
is. A wrong target accepted without review is counted with the rest (`auto_wrong`), and its floor is zero.

### 6. Calibration refitted with the traps
Three traps fall in the similarity table's top band, and all three are right. So that band now reads 17 right
shapes and 1 wrong: (17 + 1) / (18 + 2) = 0.90, which is τ_auto's default. As a result, a rule draft whose raw
confidence is 1.0 with the similarity's agreement may be accepted without review when the model does not answer
(a refusal, an answer that does not fit, the last attempt while the provider is down). The budget still sends
such a draft to review (ADR-0056). On the corpus that is one table, the expense claims, and its target is right.
This is the calibration doing what ADR-0061 says: a 0.9 has been right nine times in ten. It is open to the
founder as part of P2-Q5.

### 7. Prompt v4 waits for a measured run
`map_fields@v4` asks for every column a field holds and for the records a row names, as above. It also lists the
whole DSL, shows how a column is quoted, and says which way bills, invoices and payments go. The gateway always
uses a task's newest prompt, so v4 enters `prompts/` only together with its recorded run. That run is billed
(about $1 for the corpus and the traps) and needs the founder's agreement first. Until then the worker asks with
v3, and the benchmark replays v3's answers.

## Measured (the replayed step, v3's recorded answers)
| | Precision | Recall | F1 |
|---|---|---|---|
| Before (v3 answers kept whole) | 0.926 | 0.512 | 0.659 |
| Quoting and checking each field | 0.895 | 0.563 | 0.691 |
| Mending from the rules | 0.892 | 0.604 | 0.720 |
| What the model left out kept from the rules, and parents | 0.887 | 0.630 | 0.737 |
| With the ten traps (462 columns) | 0.893 | 0.639 | 0.745 |

- **Target:** right on 63 of 77 labelled shapes (82 %), against P2-T14's 90 %.
- **Accepted without review:** 7 shapes, all right: 5 of the 6 templated shapes (Tally's ledger entries stay a
  draft), the products feed, and the expense claims trap, accepted on the rules alone (§6).
- **Accepted and wrong:** none.
- **Floors:** F1 0.73.

## Consequences
- **Two P2-T14 targets are not met with v3's answers:** top-1 is 82 % against 90 %, and field F1 is 0.745 against
  0.85. The next step is v4's recorded run. The rest of the gap is in what the rules cannot see: targets the
  classifier and the model both miss (14 shapes), and columns of formats no rule reads.
- **A rule change can move F1:** a field that moves from the model's expression to the rules' changes the score.
  The floor keeps it from falling unseen.
- **Mending can hide a bad answer:** the notes on the version say which fields were mended, and the confidence cap
  keeps such a version in review.
- **The traps are part of the corpus:** changing a trap file means rebuilding the corpus and its snapshots
  (`DCS_UPDATE_GOLDEN=1`), as for any other file.
