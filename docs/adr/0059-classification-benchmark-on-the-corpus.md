# ADR-0059: A classification benchmark on the corpus
- Status: Accepted (P2-T4a). Extended by ADR-0080 (P2-T14a: field labels and F1, look-alike traps)
- Date: 2026-12-09
- Spec references: §6.4 step 2 (classification), §13 P2 (mapping accuracy on the corpus), §14.5 (the Messy Data
  Corpus); Phase 2 plan P2-T4 and P2-T14; ADR-0049 (rule classification), ADR-0052 and ADR-0053 (profiles),
  ADR-0057 (the CBM v1 entities)

## Context
P2-T4 adds embeddings and the model's tie-break to classification, and calibrates its confidence on the corpus. The
corpus had no labels, and the rules (ADR-0049) had been tried only on unit cases written for six entities. With 71
entities, nobody knew how often they were right. P2-T4 is split:
- **P2-T4a** (this ADR): labels, the benchmark, and the rule fixes it showed;
- **P2-T4b**: embeddings (ADR-0060, which also raises the floors);
- **P2-T4c**: the model's tie-break and the calibration;
- **P2-T4d**: the file name as a hint.

## Decision
### 1. Labels
`fixtures/corpus/labels.json` names, for each table the corpus yields, what one row is:
- `target`: the entities a person would accept, best first. A sheet of payouts to influencers may be bills, expenses
  or payments. An empty list means no CBM entity fits: calendar metadata, a VAT return's boxes, rows the parser set
  aside, the chaos files whose columns say nothing about their rows.
- `children`: what the rows also create (a member sheet's memberships);
- `note`: why, where it is not obvious.

Tables are keyed `<file>[/<archive member>] :: <table>`. The labels were set by hand, from each table's headers and
the manifest's description of the file. P2-T14 adds each column's field.

### 2. What the benchmark reads
The mapping worker classifies a profile, so the benchmark must too:
- `tests/mapping_benchmark/datasets.py` runs each corpus file through the corpus harness (Phase 1's parsers) and
  profiles each Bronze table with the ingest's profiler, in its sandbox.
- It keeps what `raw_registry.column_profile` holds, less the values: names, types, formats, semantic types, PII
  classes and counts. `mapping_worker.store.profiled_column` reads it, as it reads a stored profile.
- The result is a snapshot per file, `fixtures/corpus/expected/<file>.mapping.json`, beside the Bronze snapshot.
  `test_datasets.py` holds the snapshots to the code (`DCS_UPDATE_GOLDEN=1` rewrites them), and checks that every
  table has a label and every label names CBM entities.
- The harness calls hooks (`ON_BRONZE`) with each parse's Bronze tables while their files exist. That is the only
  change to it.

### 3. What it measures
- **Top-1**: of the tables labelled with entities, those whose target is one of them.
- **No target**: of the tables no entity fits, those left without one.
- **Confident wrong**: wrong targets at or above τ_auto (the panel's default, 90 %), over every table. These are the
  ones that could be accepted without review.
- `test_classification.py` holds floors at today's numbers: top-1 may only rise, and confident wrong may only fall.

### 4. Two rule changes it showed
- **The parent switch** (ADR-0049) made a target's parent the target when the parent read other columns. With 71
  entities it fired on facts and on references that only describe:
  - check-ins became people;
  - Shiprocket orders became locations;
  - payments became orders;
  - HubSpot deals became pipelines.
  It now applies only to a dimension that belongs to the parent. That is a `needed` reference (a membership's
  person) or any reference to a party or person (`OWNERS`: an address's party). Those are the cases it was made
  for.
- **Headers under a group** are also compared by their last part, at 0.9 of the score: `Contact / Phone` from a
  merged header row, `Amt/@Ccy` from XML, `geo.country` from JSON. A dot followed by a space shortens a word
  (`Avg. CPC`), so it does not start a group.

Over the 156 tables:
| | Before | After |
|---|---|---|
| Top-1, of the 90 labelled with an entity | 35 | 48 |
| Wrong targets at or above τ_auto | 7 | 9 |
| Right targets at or above τ_auto | 20 | 32 |
- Two tables that had no target now get one at low confidence, from grouped headers: a GST return's header
  (`data.gstin`) and an OFX sign-on block. Review catches both.
- The two extra confident-wrong answers were already wrong. The old parent switch hid them by lowering their
  confidence.

## Consequences
- The rules alone are far from the §13 target of 90 % top-1: 48 of 90. Most misses are ties between entities that
  read the same columns. Razorpay's payments fit an expense as well as a payment (5.7 each). A check-in log fits a
  person, a location, a membership, a quote, an invoice and a credit note equally (one column each). Headers cannot
  break these ties. The meaning of the columns together can: embeddings (P2-T4b) and the model (P2-T4c).
- The confidence is not calibrated. At or above τ_auto, the rules are right 32 times in 41. Until P2-T4c calibrates
  it, a wrong entity can reach automatic acceptance when the dry run passes, as it could before this change. P2-T4c
  must land before milestone B closes. (It did: ADR-0061 calibrates the confidence and the benchmark replays the
  whole mapping step; no wrong entity is accepted without review on the corpus.)
- The file name is the best hint the classification does not have. A CSV's table is called `data`. Used as a
  hint, `hubspot_deals.csv` or `returns.csv` lifts top-1 from 48 to 61 of 90 on the corpus. The name is in the
  Control DB (`upload.filename`), not in the tenant registry the worker reads. Carrying it over is P2-T4d.

  *Correction (P2-T4d, 2026-12-09)*: the tenant registry has the name. Each stream's `source_locator` holds the
  uploaded file and the archive member (`raw_registry.raw_dataset`), so the worker reads it there. Twelve of the 13
  tables were the check-in months, which the timestamp evidence of P2-T4b already gets right. With the similarity,
  the file name changes no top-1 (69 of 90). Three more right targets reach τ_auto, and no wrong one does.
- A changed parser or profiler now shows up in two snapshots: the Bronze one and the mapping one.

## Alternatives considered
- **Labels with one entity each**: a reviewer accepts any of several entities for some tables. A single label would
  count those as misses and teach the calibration that a reasonable answer is wrong.
- **Classifying the Bronze snapshots' first rows**: the worker never sees rows, only profiles. A benchmark on
  anything else would measure something else.
- **Profiling on every run instead of snapshots**: the classification test would need every parser's tools
  (mdbtools) and a minute and more of parsing, for an answer that changes only when a parser or the profiler does.
