# Connector coverage

Generated from `catalog/seed/` by `scripts/catalog_coverage.py` (ADR-0128); do not edit it by hand. An entry
without evidence (`verified_source`, `verified_at`) is a hypothesis and does not count as researched
(Phase 4 plan D11).

108 systems: 85 verified, 23 hypotheses; 3 with a DCS connector.

| API coverage | Verified | Hypotheses |
|---|---|---|
| FULL | 40 | 0 |
| PARTIAL | 38 | 18 |
| EVENTS_ONLY | 2 | 2 |
| EXPORT_ONLY | 0 | 1 |
| NONE | 5 | 2 |

| System | Categories | Deployment | API coverage | DCS connector | Auth | Webhooks | Evidence |
|---|---|---|---|---|---|---|---|
| ActiveCampaign (`activecampaign`) | marketing, email, crm | cloud | FULL | none | api_key | yes | [2026-12-21](https://developers.activecampaign.com/llms.txt) |
| Adobe Commerce (`magento_adobe_commerce`) | ecommerce | hybrid | PARTIAL | none | bearer_token, other | unknown | [2026-12-21](https://developer.adobe.com/commerce/webapi/rest/use-rest/performing-searches/) |
| Adyen (`adyen`) | payments | cloud | PARTIAL | none | unknown | yes | [2026-12-21](https://docs.adyen.com/reporting/) |
| Airtable (`airtable`) | productivity, database | cloud | FULL | none | bearer_token, oauth2 | yes | [2026-12-21](https://airtable.com/developers/web/api/list-records) |
| AiSensy (`aisensy`) | messaging, marketing | cloud | EVENTS_ONLY | none | unknown | unknown | hypothesis |
| Amazon Ads (`amazon_ads`) | advertising | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Amazon Seller Central (`amazon_seller`) | marketplace, ecommerce | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://developer-docs.amazon/sp-api/docs/orders-api-v0-use-case-guide) |
| Amplitude (`amplitude`) | analytics | cloud | FULL | none | api_key_pair | unknown | [2026-12-21](https://amplitude.com/docs/apis/analytics/export) |
| Asana (`asana`) | project_management | cloud | FULL | none | bearer_token, oauth2 | yes | [2026-12-21](https://developers.asana.com/docs/webhooks-guide) |
| BambooHR (`bamboohr`) | hr | cloud | FULL | none | oauth2, api_key | yes | [2026-12-21](https://documentation.bamboohr.com/llms.txt) |
| Basecamp (`basecamp`) | project_management | cloud | FULL | none | oauth2 | yes | [2026-12-21](https://github.com/basecamp/bc-api/blob/master/sections/todos.md) |
| BigCommerce (`bigcommerce`) | ecommerce | cloud | FULL | none | oauth2, bearer_token | yes | [2026-12-21](https://docs.bigcommerce.com/llms.txt) |
| Bitrix24 (`bitrix24`) | crm, project_management | cloud | FULL | none | oauth2, other | unknown | [2026-12-21](https://apidocs.bitrix24.com/api-reference/crm/index.html) |
| Brevo (`brevo`) | marketing, email | cloud | PARTIAL | none | api_key, oauth2 | yes | [2026-12-21](https://developers.brevo.com/docs/api-limits) |
| BUSY (`busy`) | accounting | hybrid | NONE | none | unknown | unknown | [2026-12-21](https://busy.in/) |
| Cashfree Payments (`cashfree`) | payments | cloud | PARTIAL | none | api_key_pair | yes | [2026-12-21](https://www.cashfree.com/docs/api-reference/payments/latest/settlement-reconciliation/get-all-settlements.md) |
| CleverTap (`clevertap`) | marketing, messaging | cloud | PARTIAL | none | api_key_pair | yes | [2026-12-21](https://developer.clevertap.com/docs/get-events-api) |
| ClickUp (`clickup`) | project_management | cloud | FULL | none | api_key, oauth2 | yes | [2026-12-21](https://developer.clickup.com/docs/tasks.md) |
| Close (`close`) | crm | cloud | FULL | none | api_key, oauth2 | yes | [2026-12-21](https://developer.close.com/api) |
| Copper (`copper`) | crm | cloud | PARTIAL | none | api_key, oauth2 | unknown | [2026-12-21](https://developer.copper.com/) |
| Criteo (`criteo`) | advertising | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://developers.criteo.com/marketing-solutions/docs/analytics) |
| Darwinbox (`darwinbox`) | hr, payroll | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Deel (`deel`) | payroll, hr | cloud | PARTIAL | none | bearer_token | yes | [2026-12-21](https://developer.deel.com/docs/getting-started) |
| Dukaan (`dukaan`) | ecommerce | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Etsy (`etsy`) | marketplace, ecommerce | cloud | PARTIAL | none | api_key | yes | [2026-12-21](https://developers.etsy.com/documentation/essentials/rate-limits) |
| Flipkart Seller Hub (`flipkart_seller`) | marketplace | cloud | PARTIAL | none | oauth2 | yes | [2026-12-21](https://seller.flipkart.com/api-docs/FMSAPI.html) |
| FreshBooks (`freshbooks`) | accounting | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Freshdesk (`freshdesk`) | support | cloud | FULL | none | api_key | unknown | [2026-12-21](https://developers.freshdesk.com/api/) |
| Freshsales (`freshsales`) | crm | cloud | PARTIAL | none | api_key | unknown | [2026-12-21](https://developers.freshworks.com/crm/api/) |
| Google Ads (`google_ads`) | advertising | cloud | FULL | none | oauth2 | unknown | [2026-12-21](https://developers.google.com/google-ads/api/docs/reporting/overview) |
| Google Analytics 4 (`google_analytics_4`) | analytics | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://developers.google.com/analytics/devguides/reporting/data/v1) |
| Google Search Console (`google_search_console`) | analytics, marketing | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://developers.google.com/webmaster-tools/v1/searchanalytics/query) |
| Gorgias (`gorgias`) | support, ecommerce | cloud | FULL | none | basic, oauth2 | unknown | [2026-12-21](https://developers.gorgias.com/reference/list-tickets.md) |
| greytHR (`greythr`) | hr, payroll | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Gupshup (`gupshup`) | messaging | cloud | EVENTS_ONLY | none | unknown | yes | [2026-12-21](https://docs.gupshup.io/) |
| Gusto (`gusto`) | payroll, hr | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://docs.gusto.com/app-integrations/docs/introduction) |
| Help Scout (`help_scout`) | support | cloud | FULL | none | oauth2 | yes | [2026-12-21](https://developer.helpscout.com/mailbox-api/endpoints/conversations/list-v3/) |
| Hotjar (`hotjar`) | analytics | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| HubSpot (`hubspot`) | crm, marketing | cloud | FULL | `hubspot` | oauth2 | yes | [2026-12-21](https://developers.hubspot.com/docs/api-reference/latest/crm/search-the-crm.md) |
| HubSpot Service Hub (`hubspot_service`) | support | cloud | PARTIAL | `hubspot` | oauth2 | yes | [2026-12-21](https://developers.hubspot.com/docs/api-reference/latest/crm/search-the-crm.md) |
| Interakt (`interakt`) | messaging, marketing | cloud | EVENTS_ONLY | none | unknown | unknown | hypothesis |
| Intercom (`intercom`) | support, messaging | cloud | PARTIAL | none | bearer_token, oauth2 | yes | [2026-12-21](https://developers.intercom.com/docs/references/rest-api/api.intercom.io/Tickets/ticket) |
| Jira (`jira`) | project_management | cloud | PARTIAL | none | oauth2, basic | unknown | hypothesis |
| Jira Service Management (`jira_service_management`) | support | cloud | PARTIAL | none | oauth2, basic | unknown | [2026-12-21](https://developer.atlassian.com/cloud/jira/service-desk/rest/intro/) |
| Keka HR (`keka`) | hr, payroll | cloud | FULL | none | oauth2 | yes | [2026-12-21](https://developers.keka.com/) |
| Klaviyo (`klaviyo`) | marketing, email | cloud | FULL | none | api_key, oauth2 | yes | [2026-12-21](https://developers.klaviyo.com/en/reference/api_overview) |
| Kylas (`kylas`) | crm | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| LeadSquared (`leadsquared`) | crm | cloud | FULL | none | api_key_pair | yes | [2026-12-21](https://apidocs.leadsquared.com/get-leads-by-date-range/) |
| Linear (`linear`) | project_management | cloud | FULL | none | api_key, oauth2 | yes | [2026-12-21](https://linear.app/developers/webhooks.md) |
| LinkedIn Ads (`linkedin_ads`) | advertising | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://learn.microsoft.com/en-us/linkedin/marketing/integrations/ads-reporting/getting-started) |
| Mailchimp (`mailchimp`) | marketing, email | cloud | FULL | none | api_key, oauth2 | unknown | [2026-12-21](https://mailchimp.com/developer/marketing/api/campaigns/) |
| Marg ERP 9+ (`marg_erp`) | accounting, erp | desktop | NONE | none | unknown | unknown | hypothesis |
| Matomo (`matomo`) | analytics | hybrid | FULL | none | api_key | unknown | [2026-12-21](https://developer.matomo.org/api-reference/api) |
| Meesho (`meesho`) | marketplace | cloud | EXPORT_ONLY | none | unknown | unknown | hypothesis |
| Meta Ads (`meta_ads`) | advertising | cloud | FULL | none | oauth2 | unknown | [2026-12-21](https://developers.facebook.com/docs/marketing-api/insights) |
| Microsoft Advertising (`microsoft_ads`) | advertising | cloud | FULL | none | unknown | unknown | [2026-12-21](https://learn.microsoft.com/en-us/advertising/guides/request-download-report) |
| Microsoft Dynamics 365 (`microsoft_dynamics_365`) | crm, erp | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://learn.microsoft.com/en-us/power-apps/developer/data-platform/webapi/overview) |
| Microsoft Dynamics 365 Business Central (`microsoft_business_central`) | erp, accounting | hybrid | PARTIAL | none | oauth2 | yes | [2026-12-21](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/) |
| Mixpanel (`mixpanel`) | analytics | cloud | FULL | none | basic | unknown | [2026-12-21](https://docs.mixpanel.com/reference/raw-event-export) |
| MoEngage (`moengage`) | marketing, messaging | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| monday.com (`monday`) | project_management | cloud | FULL | none | api_key, oauth2 | unknown | [2026-12-21](https://developer.monday.com/api-reference/docs/querying-board-items.md) |
| Notion (`notion`) | productivity, project_management | cloud | FULL | none | bearer_token, oauth2 | yes | [2026-12-21](https://developers.notion.com/reference/post-database-query) |
| Odoo (`odoo`) | erp, accounting | hybrid | FULL | none | api_key | unknown | [2026-12-21](https://www.odoo.com/documentation/18.0/developer/reference/external_api.html) |
| Odoo CRM (`odoo_crm`) | crm | hybrid | FULL | none | api_key | unknown | [2026-12-21](https://www.odoo.com/documentation/18.0/developer/reference/external_api.html) |
| Oracle NetSuite (`netsuite`) | erp, accounting | cloud | PARTIAL | none | oauth2, other | unknown | [2026-12-21](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/chapter_1540391670.html) |
| PayPal (`paypal`) | payments | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://developer.paypal.com/api/transaction-search/v1/search-get) |
| Paytm for Business (`paytm_business`) | payments | cloud | PARTIAL | none | other | unknown | [2026-12-21](https://www.paytmpayments.com/docs/api/settlement-api) |
| PayU India (`payu`) | payments | cloud | PARTIAL | none | other | unknown | [2026-12-21](https://docs.payu.in/reference/settlement-detail-range-api.md) |
| Personio (`personio`) | hr | cloud | PARTIAL | none | api_key_pair | yes | [2026-12-21](https://developer.personio.de/docs/getting-started-with-the-personio-api) |
| PhonePe Business (`phonepe_business`) | payments | cloud | PARTIAL | none | other | unknown | [2026-12-21](https://developer.phonepe.com/offline-integration/integrated-static-qr/transaction-list-api) |
| Pipedrive (`pipedrive`) | crm | cloud | FULL | none | api_key, oauth2 | yes | [2026-12-21](https://developers.pipedrive.com/docs/api/v1/Deals) |
| Plausible Analytics (`plausible`) | analytics | cloud | PARTIAL | none | bearer_token | unknown | [2026-12-21](https://plausible.io/docs/stats-api) |
| QuickBooks Desktop (`quickbooks_desktop`) | accounting | desktop | NONE | none | unknown | unknown | hypothesis |
| QuickBooks Online (`quickbooks_online`) | accounting | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Razorpay (`razorpay`) | payments | cloud | FULL | `razorpay` | api_key_pair | yes | [2026-12-21](https://razorpay.com/docs/api/understand.md) |
| RazorpayX (`razorpayx`) | payments, banking | cloud | PARTIAL | none | api_key_pair | yes | [2026-12-21](https://razorpay.com/docs/api/x/) |
| RazorpayX Payroll (`razorpay_payroll`) | payroll | cloud | NONE | none | unknown | unknown | [2026-12-21](https://razorpay.com/docs/payroll/integrations) |
| Rippling (`rippling`) | hr, payroll | cloud | PARTIAL | none | bearer_token | unknown | [2026-12-21](https://developer.rippling.com/documentation/rest-api/essentials/api-limits) |
| Sage Business Cloud Accounting (`sage_business_cloud`) | accounting | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Salesforce (`salesforce`) | crm | cloud | FULL | none | oauth2 | unknown | [2026-12-21](https://trailhead.salesforce.com/content/learn/modules/api_basics/api_basics_overview) |
| SAP Business One (`sap_business_one`) | erp, accounting | hybrid | PARTIAL | none | other | unknown | hypothesis |
| SAP S/4HANA (`sap_s4hana`) | erp | hybrid | PARTIAL | none | oauth2, basic | unknown | hypothesis |
| Shopify (`shopify`) | ecommerce | cloud | FULL | none | oauth2 | unknown | [2026-12-21](https://shopify.dev/docs/api/usage/access-scopes) |
| Snapchat Ads (`snapchat_ads`) | advertising | cloud | FULL | none | oauth2 | unknown | [2026-12-21](https://developers.snap.com/marketing-api/Ads-API/overview) |
| Square (`square`) | payments, pos | cloud | FULL | none | oauth2, bearer_token | yes | [2026-12-21](https://developer.squareup.com/reference/square) |
| Squarespace Commerce (`squarespace_commerce`) | ecommerce | cloud | PARTIAL | none | api_key, oauth2 | yes | [2026-12-21](https://developers.squarespace.com/commerce-apis/orders) |
| Stripe (`stripe`) | payments | cloud | FULL | none | api_key | yes | [2026-12-21](https://docs.stripe.com/api/events.md) |
| Taboola (`taboola`) | advertising | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| TallyPrime (`tally_prime`) | accounting, erp | desktop | NONE | none | unknown | unknown | [2026-12-21](https://help.tallysolutions.com/xml-integration/) |
| TikTok Ads (`tiktok_ads`) | advertising | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Trello (`trello`) | project_management | cloud | FULL | none | api_key, oauth2 | yes | [2026-12-21](https://developer.atlassian.com/cloud/trello/rest/api-group-cards/) |
| Twilio SendGrid (`sendgrid`) | email | cloud | PARTIAL | none | api_key | unknown | [2026-12-21](https://www.twilio.com/docs/sendgrid/api-reference/email-activity) |
| Vyapar (`vyapar`) | accounting | hybrid | NONE | none | unknown | unknown | [2026-12-21](https://vyaparapp.in/) |
| WATI (`wati`) | messaging, marketing | cloud | PARTIAL | none | bearer_token | yes | [2026-12-21](https://docs.wati.io/reference/introduction) |
| WebEngage (`webengage`) | marketing, messaging | cloud | NONE | none | bearer_token | unknown | [2026-12-21](https://docs.webengage.com/docs/rest-api-on-site-survey) |
| WhatsApp Business Platform (`whatsapp_business_cloud`) | messaging | cloud | EVENTS_ONLY | none | bearer_token | yes | [2026-12-21](https://developers.facebook.com/docs/whatsapp/cloud-api) |
| Wix Stores (`wix_stores`) | ecommerce | cloud | PARTIAL | none | unknown | yes | [2026-12-21](https://dev.wix.com/docs/rest/business-solutions/stores/) |
| WooCommerce (`woocommerce`) | ecommerce | self_hosted | FULL | none | api_key_pair | yes | [2026-12-21](https://woocommerce.github.io/woocommerce-rest-api-docs/) |
| Workday (`workday`) | hr, payroll, erp | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| X Ads (`x_ads`) | advertising | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Xero (`xero`) | accounting | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://github.com/XeroAPI/Xero-OpenAPI/blob/master/xero_accounting.yaml) |
| YouTube Analytics (`youtube_analytics`) | analytics, marketing | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://developers.google.com/youtube/reporting/v1/reports) |
| Zendesk (`zendesk`) | support | cloud | FULL | none | oauth2, basic | unknown | [2026-12-21](https://developer.zendesk.com/api-reference/ticketing/ticket-management/incremental_exports/) |
| Zendesk Sell (`zendesk_sell`) | crm | cloud | PARTIAL | none | oauth2, bearer_token | unknown | [2026-12-21](https://developer.zendesk.com/api-reference/sales-crm/introduction/) |
| Zoho Books (`zoho_books`) | accounting | cloud | FULL | none | oauth2 | unknown | [2026-12-21](https://www.zoho.com/books/api/v3/introduction/) |
| Zoho CRM (`zoho_crm`) | crm | cloud | FULL | none | oauth2 | yes | [2026-12-21](https://www.zoho.com/crm/developer/docs/api/v8/get-records.html) |
| Zoho Desk (`zoho_desk`) | support | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Zoho People (`zoho_people`) | hr | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://www.zoho.com/people/api/overview.html) |
