# ADR-0078: The concierge queue (M-08) and asking the DCS team about a mapping
- Status: Accepted (P2-T13d3). Builds on ADR-0063 (review items and decisions), ADR-0071 to ADR-0074 (the Workbench),
  the P1 concierge cases (`parse_worker.concierge`, P1-T8b, ADR-0035)
- Date: 2026-12-11
- Spec references: §5.10 (Concierge channel: a workflow, not technology), P7 (low-confidence results go to the
  customer's review queue, then DCS concierge), §9 M-08 (escalated reviews, onboarding help, unsupported formats),
  §8.3 (staff see tenant metadata only); Phase 2 plan P2-T13d

## Context
`concierge_case` exists since Phase 1 (Control migration 0003, row-level security per organisation): the ingest
pipeline opens `unsupported_format` and `database_too_large` cases, grouped per organisation and format. Nobody could
see or work them yet. Phase 2 adds the escalation P7 describes: a person who cannot get a dataset's mapping right in
D-03 asks DCS. The dataset, its versions and review items live in the tenant's database, which control-api never
opens, and staff must not see the tenant's data.

## Decision
1. **A customer route**, `POST /v1/mappings/{dataset_id}/help` (`mapping:write`), body `{"reason": ...}` with a reason
   from a fixed list (`wrong_entity`, `fields`, `dry_run`, `other`) and nothing else: no free text, so nothing from the
   data reaches staff by accident. `GET /v1/mappings/{dataset_id}/help` (`mapping:read`) returns the newest request
   (404 when nobody asked).
2. **The dataset is checked where it lives**: control-api runs `MappingHelpWorkflow` on queue `mapping` and waits
   (30 s, then 503), as for edits (ADR-0072). `mapping.help_subject` answers `not_found` unless the dataset is the
   tenant's and committed, otherwise what staff may see of it: row and column counts, the newest version's number,
   status, CBM target and confidence, and the reason codes of its open review items. An unmapped dataset's review item
   holds the mapping's notes, which may name columns, so it is reported by its kind alone. Never the dataset's name,
   a header, a value or a file name.
3. **One open case per dataset**: an advisory lock per organisation and dataset serialises requests; while a case is
   open, asking again returns it (`created: false`). A resolved or closed case is final; the next request opens a new
   one, as the next unreadable file does for P1 cases.
4. **The case** is a `mapping_help` row in `concierge_case`: the payload holds the dataset ID, the reason, who asked
   (a user ID) and the facts above. Opening it is audited in the organisation's chain (`concierge.case_opened`).
5. **Staff routes** in `routers/concierge_admin.py`:
   - `GET /v1/admin/concierge` (`platform:tenants:read`): cases across organisations, newest first; by default the
     active ones (open, in progress, waiting for the customer), filtered by status, kind or organisation, with counts
     by status and active cases by kind. Rows carry the payload without P1's list of uploads.
   - `GET /v1/admin/concierge/{case_id}`: the case, its payload and its history (the audit events about it, without
     IP addresses).
   - `PATCH /v1/admin/concierge/{case_id}` (`platform:concierge:write`, a new permission for `staff_support`,
     `staff_ops` and `staff_admin`): a status and/or `assign: "me" | "nobody"`. The assignee is the staff member's
     e-mail. Each change is audited in the organisation's chain (`concierge.case_updated`, with the old and new status
     and whether the case was taken or released), so the customer sees it in G-04; a request that changes nothing
     writes nothing; a final case answers 409.
   Reading is not audited: a case is tenant metadata.
6. **The pages**: D-03 shows a "DCS team" panel (the request's status, or the button and the reasons); the admin
   console's `/concierge` (Cabin) lists cases with status tabs and kind filters, and `/concierge/{id}` shows a case's
   facts and history with the form to change it.

## Consequences
- Staff can tell the customer what is wrong only from counts, CBM names and reason codes. Looking at rows needs a
  break-glass ticket (a later phase); the case page says so.
- Notifying the customer when staff change a case, and a conversation on the case, come with X-02 (P6). Until then
  the customer reads the status in D-03 and the audit log.
- The isolation suite attacks both customer routes with another tenant's dataset (404, nothing opened) and checks
  that staff routes refuse customer tokens.
