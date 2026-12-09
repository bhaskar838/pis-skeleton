# ADR-0060: Embeddings as the classifier's second signal
- Status: Accepted (P2-T4b)
- Date: 2026-12-09
- Spec references: §6.4 step 2 (classification), §13 P2 (mapping accuracy on the corpus); Phase 2 plan D5, P2-T4b,
  P2-T8; ADR-0049 (rule classification), ADR-0059 (the benchmark)

## Context
The rules get 48 of the corpus's 90 labelled tables right (ADR-0059). Most misses are ties: entities that read the
same columns. Headers cannot break those ties. What the columns mean together can.

Plan D5 chose local embeddings: `BAAI/bge-small-en-v1.5` (MIT, 384 dimensions) through fastembed, on the CPU, in
the mapping worker's image, with vectors in pgvector. It embeds metadata only, never a cell value.

## Decision
### 1. The model, run with onnxruntime
- `mapping_worker.embeddings` runs the model's ONNX graph with onnxruntime (MIT) and its tokenizer with `tokenizers`
  (Apache-2.0). It keeps the first token's vector (the model's CLS pooling), scaled to length 1.
- The model is pinned to one revision of the official repository. `fetch` checks each file against its SHA-256
  before moving it into place.
- The model is deployment-owned, not a panel value:
  - The image's `mapping` target fetches it when the image is built and sets `DCS_EMBEDDING_MODEL_DIR`.
  - The default target, used by every other Python service, does not carry its 133 MB.
  - The worker embeds the CBM when it starts, and does not start without the model (`ModelMissingError`).
- Tests, the benchmark, CI and the build server fetch the model into `~/.cache/dcs/models` (`make model`, which
  `make test-unit` and `make test-integration` run first; CI caches it).

### 2. What is embedded
- **Each entity**, once, as a passage: its label, description, field names as words, and its first six synonyms.
- **Each dataset**, as a search query over those passages: its name and its headers. No types, statistics or
  values: the rules already score the types.
- The similarity is the cosine of the two, rounded to three decimals, so that the same model gives the same answer
  on any CPU.
- The 150-odd entity vectors stay in memory (`similarity.EntityIndex`).

### 3. How the classifier uses it
- **Close entities only.** The similarity chooses among the entities that score at least `CLOSE` (0.7) times the
  best rule score. Each gets its score over the best score, plus 0.75 times its similarity. The similarity is
  scaled from the least to the most similar entity of the CBM.
- **It never lifts an entity the rules put far behind.** Without that limit, the corpus's twelve months of gym
  check-ins became memberships ("Member ID" is close in meaning to a membership). They are bookings, by 1.7 to 1.0.
- **Confidence when the signals disagree.** The rules' target, the most similar entity the rules matched and the
  chosen target should be one entity. When they are not, the confidence is at most `DISAGREE` (0.6), so a person
  looks. When they agree, the rules' confidence stands.
- **Timestamps as evidence.** A date or date-and-time column that names a timestamp field (a booking's start)
  counts toward the entity's score, at 0.8. No field reads it, because the Transform DSL cannot parse timestamps
  until P2-T5b. Evidence alone makes no candidate: an entity needs a column it can map.

### Results
Over the corpus's 156 tables (124 shapes: a shape is one tenant's headers, so twelve monthly exports count once):
| | Rules (ADR-0059) | Rules + timestamps | + similarity |
|---|---|---|---|
| Top-1, of 90 tables labelled with an entity | 48 | 63 | 69 |
| Top-1, of 68 labelled shapes | 39 | 43 | 49 |
| Wrong targets at or above τ_auto | 9 | 6 | 2 |
| Right targets at or above τ_auto | 32 | 33 | 24 |

- The benchmark measures the rules alone and the rules with the similarity. It keeps floors for both, per table and
  per shape.
- On one laptop CPU thread, embedding the CBM takes about 5 seconds when the worker starts, and a dataset about 30
  milliseconds.

## Consequences
- **Fewer automatic acceptances.** Nine fewer right answers reach τ_auto: the similarity pointed elsewhere, so they
  go to review. In exchange, four fewer wrong answers do. P2-T4c calibrates the confidence on the
  corpus and may win some of them back.
- **Two confident wrong answers remain**, for P2-T4c:
  - Amazon's US payments become order lines, at 0.92.
  - A sheet of coupon codes, which no entity fits, becomes products, at 1.0.
- **The model is small and English.** On its own it gets 50 of 90 tables right. It misses some Indian-English
  usage: "Bills Receivable" are invoices, and the model says bills. So it only chooses among entities the rules
  find close, and when it changes the rules' answer the confidence is at most 0.6.
- **Mapping Memory brings pgvector** (P2-T8). The CBM's vectors stay in memory: they change only with the code.
- A new entity needs only its label, description and synonyms to be found. The benchmark shows whether they are
  good enough.

## Deviations from plan D5
- **onnxruntime and tokenizers instead of fastembed.**
  - fastembed's dependencies would move `transformers` back two releases and `huggingface-hub` back a major
    version. docling uses both.
  - By default it downloads the model on first use. Here the model is pinned and checked when the image is built.
  - The model and its ONNX graph are the same. What fastembed would have done is the 20-odd lines of `Embedder`.
- **Entities, not each field; headers, not column signatures.** The classifier decides what a row is, so the entity
  is the unit. Matching columns to fields stays with the names and the model (ADR-0049). Embedding fields can come
  back if P2-T14's field labels show the need.
- **No pgvector yet** (see Consequences).

## Alternatives considered
- **Similarity over every entity, not only the close ones**: 58 of 90 tables and 49 of 68 shapes. It loses the
  twelve check-in months.
- **Other weights**: with the close-only rule, 0.75 and 1 give the same answers. 0.5 loses three shapes, and 2
  loses two. Cutting at 0.8 instead of 0.7 gives the same counts.
- **The blend's own ratio as the confidence**: in the experiments, at or above τ_auto it was right 27 times and
  wrong 12. Agreement between the signals sorts better: 24 right and 2 wrong.
- **Bedrock or OpenAI embeddings**: they cost money per call, need the network and are not in every region. They
  would also stop working when LLM processing is off for an organisation.
- **A larger model** (bge-base, 768 dimensions, 440 MB): three times the image size and the time per dataset, for
  a signal that only breaks ties. Revisit with P2-T14's numbers.
