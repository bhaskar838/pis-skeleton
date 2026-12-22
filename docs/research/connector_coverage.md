# Connector coverage

Generated from `catalog/seed/` by `scripts/catalog_coverage.py` (ADR-0128); do not edit it by hand. An entry
without evidence (`verified_source`, `verified_at`) is a hypothesis and does not count as researched
(Phase 4 plan D11).

49 systems: 39 verified, 10 hypotheses; 2 with a DCS connector.

| API coverage | Verified | Hypotheses |
|---|---|---|
| FULL | 16 | 0 |
| PARTIAL | 20 | 7 |
| EVENTS_ONLY | 0 | 0 |
| EXPORT_ONLY | 0 | 1 |
| NONE | 3 | 2 |

| System | Categories | Deployment | API coverage | DCS connector | Auth | Webhooks | Evidence |
|---|---|---|---|---|---|---|---|
| Adobe Commerce (`magento_adobe_commerce`) | ecommerce | hybrid | PARTIAL | none | bearer_token, other | unknown | [2026-12-21](https://developer.adobe.com/commerce/webapi/rest/use-rest/performing-searches/) |
| Adyen (`adyen`) | payments | cloud | PARTIAL | none | unknown | yes | [2026-12-21](https://docs.adyen.com/reporting/) |
| Amazon Seller Central (`amazon_seller`) | marketplace, ecommerce | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://developer-docs.amazon/sp-api/docs/orders-api-v0-use-case-guide) |
| BigCommerce (`bigcommerce`) | ecommerce | cloud | FULL | none | oauth2, bearer_token | yes | [2026-12-21](https://docs.bigcommerce.com/llms.txt) |
| Bitrix24 (`bitrix24`) | crm, project_management | cloud | FULL | none | oauth2, other | unknown | [2026-12-21](https://apidocs.bitrix24.com/api-reference/crm/index.html) |
| BUSY (`busy`) | accounting | hybrid | NONE | none | unknown | unknown | [2026-12-21](https://busy.in/) |
| Cashfree Payments (`cashfree`) | payments | cloud | PARTIAL | none | api_key_pair | yes | [2026-12-21](https://www.cashfree.com/docs/api-reference/payments/latest/settlement-reconciliation/get-all-settlements.md) |
| Close (`close`) | crm | cloud | FULL | none | api_key, oauth2 | yes | [2026-12-21](https://developer.close.com/api) |
| Copper (`copper`) | crm | cloud | PARTIAL | none | api_key, oauth2 | unknown | [2026-12-21](https://developer.copper.com/) |
| Dukaan (`dukaan`) | ecommerce | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Etsy (`etsy`) | marketplace, ecommerce | cloud | PARTIAL | none | api_key | yes | [2026-12-21](https://developers.etsy.com/documentation/essentials/rate-limits) |
| Flipkart Seller Hub (`flipkart_seller`) | marketplace | cloud | PARTIAL | none | oauth2 | yes | [2026-12-21](https://seller.flipkart.com/api-docs/FMSAPI.html) |
| FreshBooks (`freshbooks`) | accounting | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Freshsales (`freshsales`) | crm | cloud | PARTIAL | none | api_key | unknown | [2026-12-21](https://developers.freshworks.com/crm/api/) |
| HubSpot (`hubspot`) | crm, marketing | cloud | FULL | `hubspot` | oauth2 | yes | [2026-12-21](https://developers.hubspot.com/docs/api-reference/latest/crm/search-the-crm.md) |
| Kylas (`kylas`) | crm | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| LeadSquared (`leadsquared`) | crm | cloud | FULL | none | api_key_pair | yes | [2026-12-21](https://apidocs.leadsquared.com/get-leads-by-date-range/) |
| Marg ERP 9+ (`marg_erp`) | accounting, erp | desktop | NONE | none | unknown | unknown | hypothesis |
| Meesho (`meesho`) | marketplace | cloud | EXPORT_ONLY | none | unknown | unknown | hypothesis |
| Microsoft Dynamics 365 (`microsoft_dynamics_365`) | crm, erp | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://learn.microsoft.com/en-us/power-apps/developer/data-platform/webapi/overview) |
| Microsoft Dynamics 365 Business Central (`microsoft_business_central`) | erp, accounting | hybrid | PARTIAL | none | oauth2 | yes | [2026-12-21](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/) |
| Odoo (`odoo`) | erp, accounting | hybrid | FULL | none | api_key | unknown | [2026-12-21](https://www.odoo.com/documentation/18.0/developer/reference/external_api.html) |
| Odoo CRM (`odoo_crm`) | crm | hybrid | FULL | none | api_key | unknown | [2026-12-21](https://www.odoo.com/documentation/18.0/developer/reference/external_api.html) |
| Oracle NetSuite (`netsuite`) | erp, accounting | cloud | PARTIAL | none | oauth2, other | unknown | [2026-12-21](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/chapter_1540391670.html) |
| PayPal (`paypal`) | payments | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://developer.paypal.com/api/transaction-search/v1/search-get) |
| Paytm for Business (`paytm_business`) | payments | cloud | PARTIAL | none | other | unknown | [2026-12-21](https://www.paytmpayments.com/docs/api/settlement-api) |
| PayU India (`payu`) | payments | cloud | PARTIAL | none | other | unknown | [2026-12-21](https://docs.payu.in/reference/settlement-detail-range-api.md) |
| PhonePe Business (`phonepe_business`) | payments | cloud | PARTIAL | none | other | unknown | [2026-12-21](https://developer.phonepe.com/offline-integration/integrated-static-qr/transaction-list-api) |
| Pipedrive (`pipedrive`) | crm | cloud | FULL | none | api_key, oauth2 | yes | [2026-12-21](https://developers.pipedrive.com/docs/api/v1/Deals) |
| QuickBooks Desktop (`quickbooks_desktop`) | accounting | desktop | NONE | none | unknown | unknown | hypothesis |
| QuickBooks Online (`quickbooks_online`) | accounting | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Razorpay (`razorpay`) | payments | cloud | FULL | `razorpay` | api_key_pair | yes | [2026-12-21](https://razorpay.com/docs/api/understand.md) |
| RazorpayX (`razorpayx`) | payments, banking | cloud | PARTIAL | none | api_key_pair | yes | [2026-12-21](https://razorpay.com/docs/api/x/) |
| Sage Business Cloud Accounting (`sage_business_cloud`) | accounting | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Salesforce (`salesforce`) | crm | cloud | FULL | none | oauth2 | unknown | [2026-12-21](https://trailhead.salesforce.com/content/learn/modules/api_basics/api_basics_overview) |
| SAP Business One (`sap_business_one`) | erp, accounting | hybrid | PARTIAL | none | other | unknown | hypothesis |
| SAP S/4HANA (`sap_s4hana`) | erp | hybrid | PARTIAL | none | oauth2, basic | unknown | hypothesis |
| Shopify (`shopify`) | ecommerce | cloud | FULL | none | oauth2 | unknown | [2026-12-21](https://shopify.dev/docs/api/usage/access-scopes) |
| Square (`square`) | payments, pos | cloud | FULL | none | oauth2, bearer_token | yes | [2026-12-21](https://developer.squareup.com/reference/square) |
| Squarespace Commerce (`squarespace_commerce`) | ecommerce | cloud | PARTIAL | none | api_key, oauth2 | yes | [2026-12-21](https://developers.squarespace.com/commerce-apis/orders) |
| Stripe (`stripe`) | payments | cloud | FULL | none | api_key | yes | [2026-12-21](https://docs.stripe.com/api/events.md) |
| TallyPrime (`tally_prime`) | accounting, erp | desktop | NONE | none | unknown | unknown | [2026-12-21](https://help.tallysolutions.com/xml-integration/) |
| Vyapar (`vyapar`) | accounting | hybrid | NONE | none | unknown | unknown | [2026-12-21](https://vyaparapp.in/) |
| Wix Stores (`wix_stores`) | ecommerce | cloud | PARTIAL | none | unknown | yes | [2026-12-21](https://dev.wix.com/docs/rest/business-solutions/stores/) |
| WooCommerce (`woocommerce`) | ecommerce | self_hosted | FULL | none | api_key_pair | yes | [2026-12-21](https://woocommerce.github.io/woocommerce-rest-api-docs/) |
| Xero (`xero`) | accounting | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://github.com/XeroAPI/Xero-OpenAPI/blob/master/xero_accounting.yaml) |
| Zendesk Sell (`zendesk_sell`) | crm | cloud | PARTIAL | none | oauth2, bearer_token | unknown | [2026-12-21](https://developer.zendesk.com/api-reference/sales-crm/introduction/) |
| Zoho Books (`zoho_books`) | accounting | cloud | FULL | none | oauth2 | unknown | [2026-12-21](https://www.zoho.com/books/api/v3/introduction/) |
| Zoho CRM (`zoho_crm`) | crm | cloud | FULL | none | oauth2 | yes | [2026-12-21](https://www.zoho.com/crm/developer/docs/api/v8/get-records.html) |
