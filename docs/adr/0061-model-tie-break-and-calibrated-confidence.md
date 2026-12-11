# ADR-0061: The model breaks ties, and confidence is calibrated on the corpus
- Status: Accepted (P2-T4c). Amended by ADR-0080 §6 (P2-T14a: refitted with the traps, the similarity table's top
  band reaches τ_auto)
- Date: 2026-12-09
- Spec references: §6.4 steps 2 to 5 (classification, proposal, dry run, decision), §13 P2 (mapping accuracy);
  Phase 2 plan D3, P2-T4c, P2-T8, P2-T14; ADR-0048 (gateway), ADR-0055 (masked values), ADR-0059 (the benchmark),
  ADR-0060 (similarity)

## Context
The rules and the similarity get 49 of the corpus's 68 labelled shapes right (ADR-0060). Most misses are ties
between entities that read the same columns. The classifier's confidence is a rule of thumb: lower when a rival
scores almost as high, or when the signals disagree. ADR-0059 asks for that confidence to be calibrated on the
corpus before milestone B closes, so that τ_auto (0.9 by default) means "right nine times in ten".

The mapping model (GLM 5 on Bedrock, `zai.glm-5`) already sees the rule draft. Until now it was never measured: no
model answer had been recorded.

## Decision
### 1. The model breaks the classifier's ties (`map_fields@v3`)
- **Candidates, best first**: the draft's target and children, then the classifier's next three
  (`prompting.RIVALS`) by its ranking: the close entities by the blended score, then the rest
  (`Classification.candidates`).
- **The file name**: the table's file (an archive's member, else the upload), as the classifier reads it (P2-T4d).
- **"none"**: the model may answer that no candidate is what a row is. The rule draft then goes on with its entity's
  confidence at most 0.5 (`NO_FIT`), and a note asks a person to check the target.
- The prompt is new (v3, a new hash); v1 and v2 stay as released.

### 2. One recorded run of the real model
- `tests/mapping_benchmark/run_model.py` asks the model through the gateway, as the worker does: the scanner, up to
  20 masked values per column, the schema check and one repair turn. Indian tenants go to `ap-south-1`; the UK
  agency goes to `eu-west-2`. The run stops at a cost cap, and it resumes.
- It asks once per shape (a tenant's headers), on the first table of each. The answers are stored in
  `fixtures/corpus/model/zai.glm-5@map_fields@v3.json`, and the benchmark replays them with no model and no cost.
- The founder approved one run. It covered 124 shapes for **$0.568**: 387 thousand tokens in and 17 thousand out,
  with no repair turns.
  - 107 shapes were answered.
  - 16 were not asked, because no column names a field (the worker does not ask either).
  - 1 was stopped by the scanner, because a value it knows was in the prompt (`PromptLeakError`).

### 3. Confidence, calibrated (`mapping_worker.calibration`, `calibration.json`)
- **Bands** of the classifier's raw confidence: 0.5, 0.6, 0.7, 0.9 and 1.0, each up to the next.
- **One count per shape**: twelve months of one export do not count twelve times.
- **Smoothed**: each band counts one right and one wrong shape more than it saw. Fourteen right in fourteen reads
  0.94, not 1, and an empty band reads 0.5.
- **Monotone**: a band never reads lower than the band below it. Adjacent bands that would are pooled
  (pool-adjacent-violators).
- **Four tables**, one per situation the worker is in:
  - `rules`: the rules alone (no embedding model);
  - `similarity`: the rules with the similarity, used when the model does not answer;
  - `model_agrees`: the model chose the classifier's entity;
  - `model_differs`: the model chose another entity. It is never above `MODEL_ONLY` (0.85).
- The worker loads the shipped file when it starts. `classify` returns the calibrated confidence and keeps the raw
  one (`raw_confidence`), which `reconcile` reads for the two model tables.
- `tests/mapping_benchmark/test_mapping_step.py` refits the file from the corpus, the labels and the recorded
  answers. It fails when the shipped file differs; `DCS_UPDATE_GOLDEN=1` rewrites it. A changed classifier, label or
  recorded run therefore shows up as a diff of what is accepted without review.

| Band (raw) | rules | similarity | model agrees | model differs |
|---|---|---|---|---|
| below 0.6 | 0.11 (4 of 42) | 0.20 (9 of 48) | 0.45 (9 of 20) | 0.43 (2 of 5) |
| 0.6 | 0.29 (5 of 19) | 0.53 (17 of 32) | 0.72 (17 of 23) | 0.67 (3 of 3) |
| 0.7 | 0.50 (7 of 14) | 0.53 (3 of 6) | 0.72 (3 of 4) | 0.67 (0 of 1) |
| 0.9 | 0.80 (7 of 8) | 0.78 (6 of 7) | 0.78 (6 of 7) | 0.67 (none) |
| 1.0 | 0.81 (21 of 25) | 0.88 (14 of 15) | 0.94 (14 of 14) | 0.67 (none) |

(Each cell shows the value, then how many shapes in that band were right. Pooled bands share a value.)

### 4. Two fixes the run found
- **GLM 5's tool grammar** on Bedrock rejects `propertyNames` and `uniqueItems` ("Grammar error: Unimplemented
  keys"). Every `map_fields` call failed, v2 included, so the model had never answered live. The Bedrock adapter
  now leaves those keys out of the tool's schema (`tool_schema`, keeping property names that happen to match). The
  gateway still checks the answer against the full schema.
- **Single quotes**: GLM 5 writes `col('Name')` in nearly every answer, though the prompt asks for double quotes. A
  double quote has to be escaped inside the JSON answer. `reconcile` rewrites single-quoted text in double quotes
  (`double_quoted`) and changes nothing else. Without this, no answer passed the dry run, and no field the model
  shared with the rules kept the rules' confidence.

## Results on the corpus
- **The model is the strongest signal.** On the 64 labelled shapes it was asked about, it chose the right entity 54
  times; the classifier did 49 times. Every time the model differed from the classifier (39 shapes), the classifier
  was wrong:
  - the model chose another entity 9 times and was right in 5;
  - it answered "none" 30 times: right for 25 of the corpus's unlabelled shapes, wrong for 5 labelled ones.
- **The two confident wrong answers left by ADR-0060 now go to review:**
  - Amazon's US payments: the model agrees on order lines, at a raw 0.92, so the target gets 0.78.
  - The coupon codes: the model answers "none", so the target gets 0.5.
- **The mapping step, replayed** (classification, draft, recorded answer, dry run, decision at τ_auto 0.9):
  - 54 of 68 labelled shapes end on the right entity;
  - 1 is accepted without review, and it is right;
  - none is accepted with a wrong entity.

  These are the floors.

## Consequences
- **Almost everything goes to review for now.** Only "the model agrees at a raw 1.0" (0.94) reaches τ_auto. And the
  fields must still pass the dry run at 0.9 or more.
  - Without a model answer, the best a target gets is 0.88, so nothing is accepted without review. That covers LLM
    processing off, a spent budget, an unavailable model and a scanner stop. This is open question P2-Q5.
- **The model's expressions are weak.** Of the 77 answers that name an entity, 15 pass the dry run once quotes are
  fixed. The rest have:
  - column names without quotes;
  - operators the DSL does not have (`=`, `+`, `<`);
  - date formats outside quotes;
  - references written as text;
  - unknown functions.

  Such a version is stored as a draft with its problems, for a person to fix. Field accuracy is P2-T14's target
  (field F1 0.85). Ways to get there are prompt examples of the DSL and a repair turn that shows the model the dry
  run's problems; each needs another recorded run.
- **The model tables describe one model and one prompt.** Another model chosen in the panel, or a new prompt
  version, would use GLM 5's tables until a new recorded run refits them. A run is billed, so it needs the founder's
  approval.
- **The corpus is small:** 124 shapes, and 14 in `model_agrees`' top band. The tables move as the corpus grows;
  smoothing keeps a small band from promising certainty.

## Alternatives considered
- **Calibrating the classifier only**: its top band would read 0.88 with the similarity, and the model's answer
  would keep its fixed cap. That ignores the run's main finding: the model's agreement is what tells right from
  wrong (49 right and 19 wrong when it agrees; the classifier always wrong when it does not).
- **Per table, not per shape**: twelve check-in months would count twelve times, and one tenant's habits would
  set the bands.
- **No smoothing**: 14 of 14 would read 1.0, and an empty band 0. A band of three shapes would decide what is
  accepted.
- **A model-only target** (the classifier only drafts): the model is wrong in 15 unlabelled and 4 labelled shapes
  where it agrees with the classifier, and its fields are weak. It decides ties; it does not replace the rules.
- **Fixing single quotes in the prompt** (a v4 that insists on double quotes): v3 already says so. A prompt change
  also needs a new billed run, while the rewrite is deterministic and tested.
