# ADR-0135: Stripe and PayPal: payments by creation time, and a token from the app's own client credentials
- Status: Accepted (P4-T7g). Builds on ADR-0116 (the Connector SDK), ADR-0119 (connector packages), ADR-0126 (rate
  limits), ADR-0067 (mapping templates)
- Date: 2026-12-22
- Spec references: §5.4, §6.4, R7, §14.2; Phase 4 plan D3, D9

## Context
* **Stripe** answers at `api.stripe.com` with a secret key or, better, a restricted key with read permissions, as a
  bearer token. Its lists are newest first, 100 a page at most, paged by the last record's ID (`starting_after`)
  while `has_more` holds, and filtered by creation time (`created[gte]`, Unix seconds); no list filters by last change.
  The account's default API version shapes the objects unless a request names one (`Stripe-Version`). Stripe keeps
  its events, the record of every change, for 30 days.
* **PayPal** gives a business's own REST app a client ID and a secret, which the client credentials grant
  (`POST /v1/oauth2/token`) exchanges for a bearer token that lapses (`expires_in`): there is no sign-in page and no
  refresh token. Transaction Search (`GET /v1/reporting/transactions`) reads at most 31 days a request, 500 a page,
  three years back, up to three hours late; balance-affecting records only make a transaction's ID unique.

## Decision

### 1. Stripe (`connectors/stripe`)
The key is the secret (`secret_key`, `api_key` auth), checked by its form (`sk_` or `rk_`, live or test) before it is
sent; a check lists one customer. Every request pins the API version the reference documents (`2026-12-16.endive`),
so a later default version on the account changes nothing until the connector's next version. Charges, customers,
invoices and refunds are read by creation time: `created[gte]` from the cursor (`created`, Unix seconds), 100 a page,
`StripePages` passing the last ID while `has_more` holds. Amounts stay integers in the currency's smallest unit, which
the CBM's minor units already are.

### 2. What creation time misses
A charge refunded or an invoice paid after it was read keeps its first state until the stream is read again in full
(a full refresh, as for any stream). Following changes is Stripe's events' work: a later version reads
`GET /v1/events` (30 days) or takes them as webhooks (ADR-0127's signature scheme fits Stripe's); neither is built
here.

### 3. PayPal (`connectors/paypal`)
The owner pastes the app's client ID and secret (`api_key_pair`) and says live or sandbox (`environment`, default
live; `base_for` picks the host). The connector asks for a token the first time a request needs one, keeps it in the
process and asks again a minute before it lapses; the token is never stored, logged or landed. A check gets a token
(refused: `unauthorized`). `TransactionWindows` walks the range from the cursor (`transaction_info.
transaction_updated_date`; a first sync three years back) to the sync's start in 31-day windows, each read
`page` by `page` up to `total_pages`, with `fields=transaction_info,payer_info` and balance-affecting records only. A
403 is the app lacking the transaction search scope (`forbidden`).

### 4. Templates
Stripe: a charge is a payment received (its status, or `refunded`; its method from `payment_method_details.type`), a
customer a party, an invoice an invoice (`open` is issued, `uncollectible` overdue; its days in UTC), a refund a refund.
PayPal: a transaction is a payment whose sign says its direction (negative: paid), whose size and fee are in minor
units of its currency, and whose status letter (`S`, `P`, `D`, `V`) is captured, pending, failed or refunded. The event
code and the payer stay in `attributes`.

### 5. What waits
Stripe's events and webhooks (§2), payment intents, payouts, balance transactions, disputes, subscriptions, products
and prices; PayPal's balances, invoices (Invoicing API), disputes and webhooks, and a live check of which date
Transaction Search's range filters on (the reference names neither; a transaction updated outside its window is read
again only by a full refresh until then).

## Consequences
* Neither needs the OAuth broker: both credentials are typed into S-03's form and sealed like any API key (ADR-0118).
* A Stripe source shows changes to old records only after a full refresh (the sync route's `full_refresh`).
