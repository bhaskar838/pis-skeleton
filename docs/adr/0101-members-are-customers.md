# ADR-0101: Members are customers: a member row also creates its party
- Status: Accepted (P3-T4c). Builds on ADR-0065 (Mapping Spec v2: `also_creates`, `ref`), ADR-0066 (the rules'
  children), ADR-0080 (field labels and F1) and ADR-0100 (`ref.customer_count`)
- Date: 2026-12-15
- Spec references: §6.3 (party, person, membership), §13 Phase 2 ("members.xlsx → Party + Person + Membership") and
  Phase 3 (the toolkit demo on Northwind Fitness); Phase 3 plan P3-T4c, question 2 (P3-Q2)

## Context
Northwind Fitness has members, check-ins, leads and Razorpay payments, and no invoices. Phase 2 maps a members sheet
to `person` with a `membership` per row and no `party`, so `ref.customer_count`, which counts parties, would be
Locked for the business §13's demo shows it Primary for. The founder chose (P3-Q2, 2026-12-12): members also create
a party each, and `ref.revenue_by_month` reads payments received when a business has no invoices. The second half was
built with the tool (ADR-0084); this ADR is the first.

## Decision

### 1. Where: in `spec.choose`, after the proposals and before the decision
`mapping_worker.customers.customers` changes a proposal whose target is `person`, which creates a `membership` and no
`party` yet (and has room for one more child: ten at most). `spec.choose` applies it to the model's proposal and the
rules' before it decides either, so whichever wins, a member row creates its party. The model's prompt does not
change, and neither do the recorded model runs the benchmark replays (a new recording is billed): the model is asked
what it was asked before, and the rule is applied to its answer as to the rules'. A mapping template (ADR-0067) is a
known export's own mapping and is left as it is.

### 2. What the party holds
- **`type`** is `b2c`: a member is a consumer.
- **`name`** is the person's name, the proposal's own expression for `person.full_name`, when it has one.
- **`first_seen_at`** is the membership's start at midnight in the organisation's time zone: the proposal's
  expression for `membership.start_date` with each `parse_date(x, format)` read as `parse_datetime(x, format, zone)`
  and each `cast(x, date)` as `parse_datetime(x, "%Y-%m-%d", zone)` (the format `cast` reads). The DSL has no cast
  from a date to a timestamp, and wrapping the date in one (`parse_datetime(cast(…, text), …)`) passes the
  expression weight limit, so the text is read again. The zone is the one the rules read timestamps in (UTC where
  the country keeps several). A start read any other way (a spreadsheet's day number) leaves `first_seen_at` out,
  and `ref.customer_count` falls back to when the source created the row.
- **`person.party_id`** and **`membership.party_id`** are `ref(party)`, the party made from the same row, unless the
  proposal already links one of them.

No note is added: a proposal's notes say what was left out or doubted, and the party is neither; the spec shows it.

### 3. One party per row
Each row creates its own party, keyed like the person. A member who is also in the payments export (by e-mail or
phone) is two records until entity resolution (P7) merges them. Payments name no party until then either: Razorpay's
export holds the payer's e-mail and phone, not a member code.

### 4. The benchmark's labels say so
Field labels list what "a person would accept, best first" (ADR-0080 §1). Under P3-Q2 a person accepts `party.name`
for a member's name and `party.first_seen_at` for the membership's start, so the three member shapes of the corpus
list them second. Acceptance's scripted review reads each column's first choice, so it is unchanged, and so are the
`children` labels it builds its specs from. Field F1 on the recorded run is 0.7758 (precision 351/412, recall
329/462), against 0.7749 without the party; the floor rises from 0.77 to 0.775. The replay now passes each table's
time zone to `choose`, as the worker does.

## Consequences
- After a load, Northwind's DRP counts parties, so `ref.customer_count`'s requirement (ten parties) holds, and with
  the membership's subscription signal its relevance is at least 0.7: Primary (ADR-0100).
- A person accepting a member mapping in D-03 or D-04 sees the party in the spec and may remove it like any child.
  Mapping Memory remembers the party's fields of a version a person accepted (ADR-0063 §5), as it remembers the rest.
- Specs accepted before this change keep creating no party (a replay rebuilds core with the specs it has); a dataset
  mapped again, such as a new upload, does.

## Alternatives considered
- **A new prompt asking the model for the party**: a new prompt version and a new billed recording for a rule that
  needs no judgement.
- **Run the demo on Arjun Traders** (whose Tally books have invoices): the founder chose Northwind (P3-Q2).
- **One party per member code across sheets**: the three branch sheets would share parties only when their codes
  never collide; merging records is entity resolution's job (P7), not the mapping's.
- **Leave the benchmark labels alone**: the labels would then call a column filling the field the founder asked for
  wrong, and F1 would fall under its floor (0.7697, from the counts above) for a right answer.
