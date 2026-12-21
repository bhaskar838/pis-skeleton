# Connector coverage

Generated from `catalog/seed/` by `scripts/catalog_coverage.py` (ADR-0128); do not edit it by hand. An entry
without evidence (`verified_source`, `verified_at`) is a hypothesis and does not count as researched
(Phase 4 plan D11).

2 systems: 0 verified, 2 hypotheses; 2 with a DCS connector.

| API coverage | Verified | Hypotheses |
|---|---|---|
| FULL | 0 | 0 |
| PARTIAL | 0 | 2 |
| EVENTS_ONLY | 0 | 0 |
| EXPORT_ONLY | 0 | 0 |
| NONE | 0 | 0 |

| System | Categories | Deployment | API coverage | DCS connector | Auth | Webhooks | Evidence |
|---|---|---|---|---|---|---|---|
| HubSpot (`hubspot`) | crm, marketing | cloud | PARTIAL | `hubspot` | oauth2 | no | hypothesis |
| Razorpay (`razorpay`) | payments | cloud | PARTIAL | `razorpay` | api_key_pair | yes | hypothesis |
