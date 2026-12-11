# ADR-0049: Mapping proposals: rules first, the model checked against them, and the auto-accept decision
- Status: Accepted (P2-T6a1). Extended by ADR-0066 (P2-T6b: timestamps, subtotal rows, children the rows
  cannot fill, wide period columns), ADR-0067 (P2-T10: mapping templates, tried before the rules) and ADR-0080
  (P2-T14a: the model's fields typed one by one and mended from the rules)
- Date: 2026-12-08
- Spec references: §6.4 (mapping steps 2 to 5), §0 rule 4 (LLM output is a spec, never code); Phase 2 plan D3
  (the gateway), D6 (masking), D8 (the mapping flow, τ_auto); ADR-0042 (the field dictionary), ADR-0043 (the
  Transform DSL), ADR-0044 (Mapping Spec v1), ADR-0046 (the compiler), ADR-0048 (the Model Gateway)

## Context
The mapping workflow (D8) turns a profiled dataset into a Mapping Spec version. That version is then either
auto-accepted and loaded, or left as a draft for a person. Milestone A needs this for the members sheet, with the
fake model in dev and CI. Later tasks add to it:
- P2-T4: the real classifier, with embeddings and the model's tie-break, calibrated on the corpus;
- P2-T6b: row filters, unpivots and more child mappings;
- P2-T7: a dry run over sample rows;
- P2-T8: review items and Mapping Memory.

This ADR fixes the parts they build on.

## Decision
### 1. Pure steps in `services/mapping_worker`
The logic lives in plain functions with no Temporal and no database, each unit-tested:
- `classify`;
- `rules.draft`;
- `prompting.inputs`, `reconcile` and `echo_draft`;
- `spec.decide` and `spec.choose`.

The workflow, its activities and the worker's credentials come in P2-T6a2.

### 2. Rule classification
- **Scoring.** Each column is scored against each business field of each entity:
  - The header score comes from the field's name and synonyms in the field dictionary, compared as lower-case
    words: 1.0 for the same words, 0.95 for the same letters without spaces, 0.7 for a multi-word synonym inside a
    longer header.
  - That score is multiplied by how well the profiled type fits the field. A date needs a profiled format, an
    integer field an integer column. Timestamps, references and secrets get no rule.
  - Within one entity, each field takes one column and each column feeds one field, best scores first. Scores
    below 0.5 are dropped.
- **Target.** The entity with the highest score (business fields, plus 0.5 when the dataset's name is the entity or
  one of its synonyms).
  - When the top entity points at another matched entity that reads columns it does not, the entity it points at
    becomes the target. Members with many plan columns are still people, each with a membership. (ADR-0059 limits
    this to a dimension that belongs to the entity: a `needed` reference, or one to a party or person.)
- **Children** (`also_creates`): entities that point at the target and read at least one column the target does not.
- **Confidence.**
  - 1.0 unless an entity that is not a child scores above 0.7 of the target. From there it falls linearly to 0.5.
  - It is at most 0.6 when the target rests on one column.

### 3. The rule draft
Each match becomes the plainest DSL expression for its field's type:

| Field type | Expression |
|---|---|
| text | `trim` |
| e-mail | `email_norm` |
| phone | `phone_e164` with the organisation's country (no rule without one) |
| enum | `lower(trim)` |
| country and currency | `upper(trim)` |
| yes/no and integer | `cast` |
| decimal | `parse_amount` with the country's amount locale |
| money | `to_minor(parse_amount)` with the dataset's currency column, or the books' currency, which also fills `currency`; no rule without either (ADR-0050) |
| date | `parse_date` with the profiled format |

- **References.** A child's reference to the target is `ref(<target>)`.
- **Source key.** It is a key-like column (its header ends in id, code, no, number or key):
  - filled and unique in the profile: confidence 1.0;
  - filled with at most 10 % repeats: 0.8.

  Without one, it is `hash_id` over every non-empty column, at 0.8. That keeps rows apart but cannot follow a row
  whose values change, so a person confirms it.
- **Unmapped columns** stay in `attributes` (ADR-0046).

The draft needs no model. It is the whole proposal when `llm_processing` is `off` (ADR-0048), and the model's
starting point otherwise.

### 4. The `map_fields@v1` prompt
- **Inputs, metadata only** (until masking, D6):
  - **The dataset:** each column's name, header, profiled type and format, the day/month ambiguity flag, the share
    of missing values and the distinct estimate.
  - **Candidate entities:** the target, its children and two rivals, each with its fields' type, description,
    synonyms, enum values, required flag and reference.
  - **The locale:** the country, the currency, the amount locale and the phone region.
  - **The rule draft.**

  No cell value is sent, and no minimum or maximum either: those are values from the file.
- **JSON escaping.** `<` and `>` are escaped in the JSON inputs, so a column name cannot open or close the draft's
  `<draft>` tags.
- **The answer** is the spec fragment: target, `also_creates`, `source_pk`, the fields with a confidence each, and
  child mappings. Its schema is in the prompt file (ADR-0048).
- **The dev and CI model.** In dev and CI the fake provider answers with `echo_draft`: the rule draft taken from
  the prompt. A local run therefore maps exactly what the rules found, without a model or its cost.

### 5. Reconciling the model's answer
- **The model agrees with the rules** (same target and children; a field or the key reads the same columns): the
  rules' confidence stands. The model's expression is kept, so it may, for example, add `title` to a name.
- **Anything only the model proposed** is capped at **0.85**, below τ_auto's default of 0.90:
  - another entity or other children;
  - a field the rules did not propose;
  - another column for a field;
  - another source key.

  Until P2-T4 calibrates the model's confidence on the corpus, a person checks what only the model saw. Each such
  part leaves a note for the reviewer.

### 6. The document, the dry run and the decision
- **The document.** The proposal becomes a Mapping Spec v1 document. It carries a confidence per field, the
  proposal's confidence and its proposer (`rules:names@1`, or `llm:<model>:map_fields@v1`). The proposal's
  confidence is its weakest part: the entity choice, the key or any field. One doubtful column is enough to send the
  whole spec to a person.
- **The dry run** compiles the document as if it were accepted (`dcs_transform.compile_spec`). That checks:
  - the contract;
  - the CBM's entities and fields;
  - required fields;
  - every expression, type-checked against its field and this dataset's columns.

  P2-T7 adds a run over sample rows.
- **The decision.** `AUTO_ACCEPTED` when the dry run passes and the confidence reaches τ_auto; otherwise `DRAFT`,
  with the dry run's problems and the notes.
- **The choice between proposals.**
  - The model's proposal is used when it is at least a valid draft (the contract and the CBM).
  - Otherwise the rule draft is used, with a note. The rule draft can still be auto-accepted on its own merits.
  - When neither is valid, nothing is stored.

## Consequences
- **The milestone A slice:** the members sheet (member ID, name, mobile, e-mail, joining date, plan, fee) becomes
  person plus membership with confidence 1.0 and is auto-accepted. Both the rules and the echoing fake reach that
  result.
- **The model alone never auto-accepts** anything the rules did not also find, until calibration (P2-T4). This
  costs reviews on messy sheets; it buys safety while the model's accuracy is unmeasured.
- **The score values** (0.5, 0.7, 0.85 and the rest) are constants in the code, not panel settings. They describe
  the algorithm, and the corpus benchmark (P2-T14) is what changes them. τ_auto, the policy, is a panel setting
  (P2-T6a2).

## Alternatives considered
- **Trust the model's own confidence:** models are poorly calibrated, and an unmeasured one should not decide alone.
- **Rules only until P2-T4:** the gateway and the prompt would go untested until then, and milestone A asks for
  proposals through the gateway.
- **Average the fields' confidences:** one wrong column among many sure ones would still auto-accept a spec that
  loads the wrong data.
