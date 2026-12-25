# Connector coverage

Generated from `catalog/seed/` by `scripts/catalog_coverage.py` (ADR-0128); do not edit it by hand. An entry
without evidence (`verified_source`, `verified_at`) is a hypothesis and does not count as researched
(Phase 4 plan D11).

202 systems: 162 verified, 40 hypotheses; 31 with a DCS connector.

| API coverage | Verified | Hypotheses |
|---|---|---|
| FULL | 57 | 0 |
| PARTIAL | 79 | 30 |
| EVENTS_ONLY | 2 | 2 |
| EXPORT_ONLY | 0 | 4 |
| NONE | 24 | 4 |

| System | Categories | Deployment | API coverage | DCS connector | Auth | Webhooks | Evidence |
|---|---|---|---|---|---|---|---|
| Account Aggregator (`account_aggregator`) | banking | cloud | NONE | none | unknown | unknown | [2026-12-22](https://sahamati.org.in/financial-information-user-fiu/) |
| ActiveCampaign (`activecampaign`) | marketing, email, crm | cloud | FULL | none | api_key | yes | [2026-12-21](https://developers.activecampaign.com/llms.txt) |
| Acuity Scheduling (`acuity_scheduling`) | productivity, vertical_saas | cloud | PARTIAL | none | basic, oauth2 | unknown | [2026-12-22](https://developers.acuityscheduling.com/reference/quick-start) |
| Adobe Commerce (`magento_adobe_commerce`) | ecommerce | hybrid | PARTIAL | none | bearer_token, other | unknown | [2026-12-21](https://developer.adobe.com/commerce/webapi/rest/use-rest/performing-searches/) |
| Adyen (`adyen`) | payments | cloud | PARTIAL | none | unknown | yes | [2026-12-21](https://docs.adyen.com/reporting/) |
| AfterShip (`aftership`) | logistics | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Aircall (`aircall`) | telephony | cloud | PARTIAL | none | basic, oauth2 | yes | [2026-12-22](https://developers.aircall.io/api-references) |
| Airtable (`airtable`) | productivity, database | cloud | FULL | none | bearer_token, oauth2 | yes | [2026-12-21](https://airtable.com/developers/web/api/list-records) |
| AiSensy (`aisensy`) | messaging, marketing | cloud | EVENTS_ONLY | none | unknown | unknown | hypothesis |
| Amazon Ads (`amazon_ads`) | advertising | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Amazon Redshift (`redshift`) | data_warehouse | cloud | NONE | none | unknown | unknown | [2026-12-22](https://docs.aws.amazon.com/redshift/latest/mgmt/data-api.html) |
| Amazon Seller Central (`amazon_seller`) | marketplace, ecommerce | cloud | PARTIAL | `amazon_seller` | oauth2 | unknown | [2026-12-21](https://developer-docs.amazon/sp-api/docs/orders-api-v0-use-case-guide) |
| Amplitude (`amplitude`) | analytics | cloud | FULL | none | api_key_pair | unknown | [2026-12-21](https://amplitude.com/docs/apis/analytics/export) |
| Asana (`asana`) | project_management | cloud | FULL | none | bearer_token, oauth2 | yes | [2026-12-21](https://developers.asana.com/docs/webhooks-guide) |
| BambooHR (`bamboohr`) | hr | cloud | FULL | none | oauth2, api_key | yes | [2026-12-21](https://documentation.bamboohr.com/llms.txt) |
| Basecamp (`basecamp`) | project_management | cloud | FULL | none | oauth2 | yes | [2026-12-21](https://github.com/basecamp/bc-api/blob/master/sections/todos.md) |
| BigCommerce (`bigcommerce`) | ecommerce | cloud | FULL | none | oauth2, bearer_token | yes | [2026-12-21](https://docs.bigcommerce.com/llms.txt) |
| Bigin by Zoho CRM (`bigin`) | crm | cloud | PARTIAL | none | oauth2 | yes | [2026-12-22](https://www.bigin.com/developer/docs/apis/v2/get-records.html) |
| Bitrix24 (`bitrix24`) | crm, project_management | cloud | FULL | none | oauth2, other | unknown | [2026-12-21](https://apidocs.bitrix24.com/api-reference/crm/index.html) |
| Box (`box`) | storage | cloud | FULL | none | oauth2 | yes | [2026-12-22](https://developer.box.com/reference/get-events) |
| Brevo (`brevo`) | marketing, email | cloud | PARTIAL | none | api_key, oauth2 | yes | [2026-12-21](https://developers.brevo.com/docs/api-limits) |
| BUSY (`busy`) | accounting | hybrid | NONE | none | unknown | unknown | [2026-12-21](https://busy.in/) |
| Calendly (`calendly`) | productivity | cloud | PARTIAL | none | bearer_token, oauth2 | yes | [2026-12-22](https://developer.calendly.com/docs/webhooks/overview) |
| Cashfree Payments (`cashfree`) | payments | cloud | PARTIAL | none | api_key_pair | yes | [2026-12-21](https://www.cashfree.com/docs/api-reference/payments/latest/settlement-reconciliation/get-all-settlements.md) |
| Chargebee (`chargebee`) | payments, accounting | cloud | PARTIAL | none | basic | unknown | [2026-12-22](https://apidocs.chargebee.com/docs/api/subscriptions/list-subscriptions) |
| CleverTap (`clevertap`) | marketing, messaging | cloud | PARTIAL | none | api_key_pair | yes | [2026-12-21](https://developer.clevertap.com/docs/get-events-api) |
| ClickHouse (`clickhouse`) | data_warehouse, database | hybrid | NONE | none | unknown | unknown | [2026-12-22](https://clickhouse.com/docs/interfaces/http) |
| ClickUp (`clickup`) | project_management | cloud | FULL | none | api_key, oauth2 | yes | [2026-12-21](https://developer.clickup.com/docs/tasks.md) |
| Close (`close`) | crm | cloud | FULL | none | api_key, oauth2 | yes | [2026-12-21](https://developer.close.com/api) |
| Copper (`copper`) | crm | cloud | PARTIAL | none | api_key, oauth2 | unknown | [2026-12-21](https://developer.copper.com/) |
| Criteo (`criteo`) | advertising | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://developers.criteo.com/marketing-solutions/docs/analytics) |
| Darwinbox (`darwinbox`) | hr, payroll | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Databricks SQL (`databricks_sql`) | data_warehouse | cloud | NONE | none | unknown | unknown | [2026-12-22](https://docs.databricks.com/aws/en/dev-tools/sql-execution-tutorial) |
| Deel (`deel`) | payroll, hr | cloud | PARTIAL | none | bearer_token | yes | [2026-12-21](https://developer.deel.com/docs/getting-started) |
| Delhivery (`delhivery`) | logistics | cloud | PARTIAL | none | unknown | yes | [2026-12-22](https://delhivery-express-api-doc.readme.io/reference/order-tracking-api.md) |
| Docusign (`docusign`) | productivity | cloud | PARTIAL | none | oauth2 | yes | [2026-12-22](https://developers.docusign.com/docs/esign-rest-api/reference/envelopes/envelopes/liststatuschanges/) |
| Dropbox (`dropbox`) | storage | cloud | FULL | `dropbox` | oauth2 | yes | [2026-12-22](https://docs.dropboxapi.com/dropbox-api/docs/webhooks) |
| Dukaan (`dukaan`) | ecommerce | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Easebuzz (`easebuzz`) | payments | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| EasyPost (`easypost`) | logistics | cloud | PARTIAL | none | basic | yes | [2026-12-22](https://docs.easypost.com/docs/shipments) |
| Ecwid (`ecwid`) | ecommerce | cloud | PARTIAL | none | unknown | unknown | [2026-12-22](https://docs.ecwid.com/get-started/set-up-your-dev-environment-in-ecwid.md) |
| Etsy (`etsy`) | marketplace, ecommerce | cloud | PARTIAL | none | api_key | yes | [2026-12-21](https://developers.etsy.com/documentation/essentials/rate-limits) |
| Exotel (`exotel`) | telephony | cloud | PARTIAL | none | basic | unknown | [2026-12-22](https://developer.exotel.com/docs/voice-v1/api-reference/call-details) |
| Firebird (`firebird`) | database | self_hosted | NONE | none | unknown | unknown | [2026-12-22](https://firebirdsql.org/en/odbc-driver/) |
| FitnessForce (`fitness_force`) | fitness | cloud | EXPORT_ONLY | none | unknown | unknown | hypothesis |
| Flipkart Seller Hub (`flipkart_seller`) | marketplace | cloud | PARTIAL | none | oauth2 | yes | [2026-12-21](https://seller.flipkart.com/api-docs/FMSAPI.html) |
| FreshBooks (`freshbooks`) | accounting | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Freshchat (`freshchat`) | messaging, support | cloud | PARTIAL | none | bearer_token | unknown | [2026-12-22](https://developers.freshchat.com/api/) |
| Freshdesk (`freshdesk`) | support | cloud | FULL | `freshdesk` | api_key | unknown | [2026-12-21](https://developers.freshdesk.com/api/) |
| Freshsales (`freshsales`) | crm | cloud | PARTIAL | `freshsales` | api_key | unknown | [2026-12-21](https://developers.freshworks.com/crm/api/) |
| Freshservice (`freshservice`) | support | cloud | PARTIAL | none | basic, oauth2 | unknown | [2026-12-22](https://api.freshservice.com/) |
| Front (`front`) | support, communication | cloud | PARTIAL | none | oauth2, api_key | unknown | [2026-12-22](https://dev.frontapp.com/reference/introduction) |
| Glofox (`glofox`) | fitness, vertical_saas | cloud | NONE | none | unknown | unknown | [2026-12-22](https://www.glofox.com/) |
| Gmail (`gmail`) | email, communication | cloud | FULL | none | oauth2 | yes | [2026-12-22](https://developers.google.com/workspace/gmail/api/guides/push) |
| GoFrugal (`gofrugal`) | pos, retail | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Google Ads (`google_ads`) | advertising | cloud | FULL | `google_ads` | oauth2 | unknown | [2026-12-21](https://developers.google.com/google-ads/api/docs/reporting/overview) |
| Google Analytics 4 (`google_analytics_4`) | analytics | cloud | PARTIAL | `google_analytics_4` | oauth2 | unknown | [2026-12-21](https://developers.google.com/analytics/devguides/reporting/data/v1) |
| Google BigQuery (`bigquery`) | data_warehouse | cloud | NONE | none | unknown | unknown | [2026-12-22](https://docs.cloud.google.com/bigquery/docs/reference/rest) |
| Google Business Profile (`google_business_profile`) | marketing | cloud | PARTIAL | none | unknown | yes | [2026-12-22](https://developers.google.com/my-business/content/limits.md.txt) |
| Google Drive (`google_drive`) | storage | cloud | FULL | `google_drive` | oauth2 | unknown | [2026-12-22](https://developers.google.com/workspace/drive/api/guides/api-specific-auth) |
| Google Forms (`google_forms`) | productivity | cloud | FULL | none | oauth2 | yes | [2026-12-22](https://developers.google.com/workspace/forms/api/reference/rest/v1/forms.responses/list) |
| Google Search Console (`google_search_console`) | analytics, marketing | cloud | PARTIAL | `google_search_console` | oauth2 | unknown | [2026-12-21](https://developers.google.com/webmaster-tools/v1/searchanalytics/query) |
| Google Sheets (`google_sheets`) | productivity | cloud | FULL | `google_drive` | oauth2 | unknown | [2026-12-22](https://developers.google.com/workspace/sheets/api/guides/concepts) |
| Gorgias (`gorgias`) | support, ecommerce | cloud | FULL | none | basic, oauth2 | unknown | [2026-12-21](https://developers.gorgias.com/reference/list-tickets.md) |
| Greenhouse (`greenhouse`) | hr | cloud | PARTIAL | none | unknown | unknown | [2026-12-22](https://harvestdocs.greenhouse.io/) |
| greytHR (`greythr`) | hr, payroll | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Gupshup (`gupshup`) | messaging | cloud | EVENTS_ONLY | none | unknown | yes | [2026-12-21](https://docs.gupshup.io/) |
| Gusto (`gusto`) | payroll, hr | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://docs.gusto.com/app-integrations/docs/introduction) |
| Harvest (`harvest`) | project_management | cloud | PARTIAL | none | bearer_token | unknown | [2026-12-22](https://help.getharvest.com/api-v2/timesheets-api/timesheets/time-entries/) |
| Help Scout (`help_scout`) | support | cloud | FULL | none | oauth2 | yes | [2026-12-21](https://developer.helpscout.com/mailbox-api/endpoints/conversations/list-v3/) |
| Hotjar (`hotjar`) | analytics | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| HubSpot (`hubspot`) | crm, marketing | cloud | FULL | `hubspot` | oauth2 | yes | [2026-12-21](https://developers.hubspot.com/docs/api-reference/latest/crm/search-the-crm.md) |
| HubSpot Service Hub (`hubspot_service`) | support | cloud | PARTIAL | `hubspot` | oauth2 | yes | [2026-12-21](https://developers.hubspot.com/docs/api-reference/latest/crm/search-the-crm.md) |
| IBM Db2 for i (`db2_ibm_i`) | database | self_hosted | NONE | none | unknown | unknown | [2026-12-22](https://github.com/IBM/JTOpen) |
| IBM Informix (`informix`) | database | self_hosted | NONE | none | unknown | unknown | [2026-12-22](https://www.ibm.com/docs/en/informix-servers/14.10) |
| Instamojo (`instamojo`) | payments, ecommerce | cloud | PARTIAL | none | bearer_token | unknown | [2026-12-22](https://docs.instamojo.com/reference/get-payment-details-1.md) |
| Interakt (`interakt`) | messaging, marketing | cloud | EVENTS_ONLY | none | unknown | unknown | hypothesis |
| Intercom (`intercom`) | support, messaging | cloud | PARTIAL | none | bearer_token, oauth2 | yes | [2026-12-21](https://developers.intercom.com/docs/references/rest-api/api.intercom.io/Tickets/ticket) |
| Jira (`jira`) | project_management | cloud | PARTIAL | none | oauth2, basic | unknown | hypothesis |
| Jira Service Management (`jira_service_management`) | support | cloud | PARTIAL | none | oauth2, basic | unknown | [2026-12-21](https://developer.atlassian.com/cloud/jira/service-desk/rest/intro/) |
| Jotform (`jotform`) | productivity | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Keka HR (`keka`) | hr, payroll | cloud | FULL | none | oauth2 | yes | [2026-12-21](https://developers.keka.com/) |
| Kit (`kit`) | email, marketing | cloud | PARTIAL | none | api_key, oauth2 | unknown | [2026-12-22](https://developers.kit.com/api-reference/subscribers/list-subscribers) |
| Klaviyo (`klaviyo`) | marketing, email | cloud | FULL | `klaviyo` | api_key, oauth2 | yes | [2026-12-21](https://developers.klaviyo.com/en/reference/api_overview) |
| Knowlarity (`knowlarity`) | telephony | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Kylas (`kylas`) | crm | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| LeadSquared (`leadsquared`) | crm | cloud | FULL | `leadsquared` | api_key_pair | yes | [2026-12-21](https://apidocs.leadsquared.com/get-leads-by-date-range/) |
| Lever (`lever`) | hr | cloud | FULL | none | basic, oauth2 | yes | [2026-12-22](https://hire.lever.co/developer/documentation) |
| Lightspeed Retail (`lightspeed`) | pos, retail | cloud | FULL | none | oauth2 | yes | [2026-12-22](https://x-series-api.lightspeedhq.com/) |
| Linear (`linear`) | project_management | cloud | FULL | none | api_key, oauth2 | yes | [2026-12-21](https://linear.app/developers/webhooks.md) |
| LinkedIn Ads (`linkedin_ads`) | advertising | cloud | PARTIAL | `linkedin_ads` | oauth2 | unknown | [2026-12-21](https://learn.microsoft.com/en-us/linkedin/marketing/integrations/ads-reporting/getting-started) |
| Loyverse POS (`loyverse`) | pos, retail | cloud | PARTIAL | none | unknown | unknown | [2026-12-22](https://loyverse.com/loyverse-pos-api) |
| Mailchimp (`mailchimp`) | marketing, email | cloud | FULL | `mailchimp` | api_key, oauth2 | unknown | [2026-12-21](https://mailchimp.com/developer/marketing/api/campaigns/) |
| MailerLite (`mailerlite`) | email, marketing | cloud | PARTIAL | none | api_key | yes | [2026-12-22](https://developers.mailerlite.com/api/subscribers) |
| Marg ERP 9+ (`marg_erp`) | accounting, erp | desktop | NONE | none | unknown | unknown | hypothesis |
| MariaDB (`mariadb`) | database | hybrid | NONE | none | unknown | unknown | [2026-12-22](https://mariadb.com/docs/server/server-management/server-monitoring-logs/binary-log/overview-of-the-binary-log) |
| Matomo (`matomo`) | analytics | hybrid | FULL | none | api_key | unknown | [2026-12-21](https://developer.matomo.org/api-reference/api) |
| Meesho (`meesho`) | marketplace | cloud | EXPORT_ONLY | none | unknown | unknown | hypothesis |
| Meta Ads (`meta_ads`) | advertising | cloud | FULL | `meta_ads` | oauth2 | unknown | [2026-12-21](https://developers.facebook.com/docs/marketing-api/insights) |
| Microsoft Access (`microsoft_access`) | database | desktop | NONE | none | unknown | unknown | [2026-12-25](https://learn.microsoft.com/en-us/sql/odbc/microsoft/desktop-database-drivers-architecture) |
| Microsoft Advertising (`microsoft_ads`) | advertising | cloud | FULL | none | unknown | unknown | [2026-12-21](https://learn.microsoft.com/en-us/advertising/guides/request-download-report) |
| Microsoft Dynamics 365 (`microsoft_dynamics_365`) | crm, erp | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://learn.microsoft.com/en-us/power-apps/developer/data-platform/webapi/overview) |
| Microsoft Dynamics 365 Business Central (`microsoft_business_central`) | erp, accounting | hybrid | PARTIAL | none | oauth2 | yes | [2026-12-21](https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/api-reference/v2.0/) |
| Microsoft Excel Online (`microsoft_excel_online`) | productivity | cloud | FULL | none | oauth2 | unknown | [2026-12-22](https://learn.microsoft.com/en-us/graph/api/resources/excel) |
| Microsoft OneDrive (`onedrive`) | storage | cloud | FULL | `onedrive` | oauth2 | unknown | [2026-12-22](https://learn.microsoft.com/en-us/onedrive/developer/rest-api/) |
| Microsoft Outlook (`outlook`) | email, communication | cloud | FULL | none | oauth2 | yes | [2026-12-22](https://learn.microsoft.com/en-us/graph/delta-query-messages) |
| Microsoft SharePoint (`sharepoint`) | storage, productivity | cloud | FULL | `onedrive` | oauth2 | unknown | [2026-12-22](https://learn.microsoft.com/en-us/graph/api/resources/sharepoint) |
| Microsoft SQL Server (`mssql`) | database | hybrid | NONE | none | unknown | unknown | [2026-12-22](https://learn.microsoft.com/en-us/sql/relational-databases/track-changes/about-change-tracking-sql-server) |
| Microsoft Teams (`microsoft_teams`) | communication, messaging | cloud | PARTIAL | none | oauth2 | yes | [2026-12-22](https://learn.microsoft.com/en-us/graph/api/chatmessage-delta) |
| Mindbody (`mindbody`) | fitness, vertical_saas | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Mixpanel (`mixpanel`) | analytics | cloud | FULL | none | basic | unknown | [2026-12-21](https://docs.mixpanel.com/reference/raw-event-export) |
| MoEngage (`moengage`) | marketing, messaging | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Mollie (`mollie`) | payments | cloud | PARTIAL | none | api_key, oauth2 | yes | [2026-12-22](https://docs.mollie.com/reference/list-payments) |
| monday.com (`monday`) | project_management | cloud | FULL | none | api_key, oauth2 | unknown | [2026-12-21](https://developer.monday.com/api-reference/docs/querying-board-items.md) |
| MongoDB (`mongodb`) | database | hybrid | NONE | none | unknown | unknown | [2026-12-22](https://www.mongodb.com/docs/manual/changestreams/) |
| MSG91 (`msg91`) | messaging | cloud | PARTIAL | none | api_key | unknown | [2026-12-22](https://docs.msg91.com/sms) |
| MySQL (`mysql`) | database | hybrid | NONE | none | unknown | unknown | [2026-12-22](https://dev.mysql.com/doc/refman/8.4/en/binary-log.html) |
| Notion (`notion`) | productivity, project_management | cloud | FULL | none | bearer_token, oauth2 | yes | [2026-12-21](https://developers.notion.com/reference/post-database-query) |
| Odoo (`odoo`) | erp, accounting | hybrid | FULL | `odoo` | api_key | unknown | [2026-12-21](https://www.odoo.com/documentation/18.0/developer/reference/external_api.html) |
| Odoo CRM (`odoo_crm`) | crm | hybrid | FULL | none | api_key | unknown | [2026-12-21](https://www.odoo.com/documentation/18.0/developer/reference/external_api.html) |
| Omnisend (`omnisend`) | email, marketing | cloud | PARTIAL | none | api_key, oauth2 | unknown | [2026-12-22](https://api-docs.omnisend.com/reference/get_contacts.md) |
| OpenCart (`opencart`) | ecommerce | self_hosted | NONE | none | unknown | unknown | hypothesis |
| Oracle Database (`oracle`) | database | hybrid | NONE | none | unknown | unknown | [2026-12-22](https://docs.oracle.com/en/database/oracle/oracle-database/23/sutil/oracle-logminer-utility.html) |
| Oracle NetSuite (`netsuite`) | erp, accounting | cloud | PARTIAL | none | oauth2, other | unknown | [2026-12-21](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/chapter_1540391670.html) |
| Ozonetel (`ozonetel`) | telephony | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Paddle (`paddle`) | payments | cloud | FULL | none | api_key | yes | [2026-12-22](https://developer.paddle.com/api-reference/transactions/list-transactions) |
| PayPal (`paypal`) | payments | cloud | PARTIAL | `paypal` | api_key_pair | unknown | [2026-12-21](https://developer.paypal.com/api/transaction-search/v1/search-get) |
| Paytm for Business (`paytm_business`) | payments | cloud | PARTIAL | none | other | unknown | [2026-12-21](https://www.paytmpayments.com/docs/api/settlement-api) |
| PayU India (`payu`) | payments | cloud | PARTIAL | none | other | unknown | [2026-12-21](https://docs.payu.in/reference/settlement-detail-range-api.md) |
| Personio (`personio`) | hr | cloud | PARTIAL | none | api_key_pair | yes | [2026-12-21](https://developer.personio.de/docs/getting-started-with-the-personio-api) |
| Petpooja (`petpooja`) | pos, hospitality | cloud | NONE | none | unknown | unknown | [2026-12-22](https://www.petpooja.com/poss) |
| PhonePe Business (`phonepe_business`) | payments | cloud | PARTIAL | none | other | unknown | [2026-12-21](https://developer.phonepe.com/offline-integration/integrated-static-qr/transaction-list-api) |
| Pipedrive (`pipedrive`) | crm | cloud | FULL | `pipedrive` | api_key, oauth2 | yes | [2026-12-21](https://developers.pipedrive.com/docs/api/v1/Deals) |
| Plausible Analytics (`plausible`) | analytics | cloud | PARTIAL | none | bearer_token | unknown | [2026-12-21](https://plausible.io/docs/stats-api) |
| PostgreSQL (`postgres`) | database | hybrid | NONE | none | unknown | unknown | [2026-12-22](https://www.postgresql.org/docs/current/logicaldecoding-explanation.html) |
| Practo (`practo`) | clinic | cloud | EXPORT_ONLY | none | unknown | unknown | hypothesis |
| PrestaShop (`prestashop`) | ecommerce | self_hosted | PARTIAL | none | api_key | unknown | [2026-12-22](https://devdocs.prestashop-project.org/9/webservice/tutorials/creating-access/) |
| QuickBooks Desktop (`quickbooks_desktop`) | accounting | desktop | NONE | none | unknown | unknown | hypothesis |
| QuickBooks Online (`quickbooks_online`) | accounting | cloud | PARTIAL | `quickbooks_online` | oauth2 | unknown | [2026-12-22](https://github.com/intuit/QuickBooks-V3-Java-SDK/blob/develop/ipp-v3-java-data/src/main/xsd/Finance.xsd) |
| Razorpay (`razorpay`) | payments | cloud | FULL | `razorpay` | api_key_pair | yes | [2026-12-21](https://razorpay.com/docs/api/understand.md) |
| RazorpayX (`razorpayx`) | payments, banking | cloud | PARTIAL | none | api_key_pair | yes | [2026-12-21](https://razorpay.com/docs/api/x/) |
| RazorpayX Payroll (`razorpay_payroll`) | payroll | cloud | NONE | none | unknown | unknown | [2026-12-21](https://razorpay.com/docs/payroll/integrations) |
| Recurly (`recurly`) | payments | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Restroworks (`posist`) | pos, hospitality | cloud | PARTIAL | none | oauth2, bearer_token | yes | [2026-12-22](https://www.restroworks.com/restroworks-api/) |
| RingCentral (`ringcentral`) | telephony | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-22](https://developers.ringcentral.com/guide/voice/call-log/api) |
| Rippling (`rippling`) | hr, payroll | cloud | PARTIAL | none | bearer_token | unknown | [2026-12-21](https://developer.rippling.com/documentation/rest-api/essentials/api-limits) |
| Sage Business Cloud Accounting (`sage_business_cloud`) | accounting | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Salesforce (`salesforce`) | crm | cloud | FULL | `salesforce` | oauth2 | unknown | [2026-12-21](https://trailhead.salesforce.com/content/learn/modules/api_basics/api_basics_overview) |
| SAP ASE (`sybase_ase`) | database | self_hosted | NONE | none | unknown | unknown | hypothesis |
| SAP Business One (`sap_business_one`) | erp, accounting | hybrid | PARTIAL | none | other | unknown | hypothesis |
| SAP S/4HANA (`sap_s4hana`) | erp | hybrid | PARTIAL | none | oauth2, basic | unknown | hypothesis |
| Shippo (`shippo`) | logistics | cloud | PARTIAL | none | api_key | unknown | [2026-12-22](https://docs.goshippo.com/guides/api-quickstart.md) |
| Shiprocket (`shiprocket`) | logistics | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| ShipStation (`shipstation`) | logistics | cloud | FULL | none | unknown | yes | [2026-12-22](https://www.shipstation.com/docs/api/orders/list-orders/) |
| Shipway (`shipway`) | logistics | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Shopify (`shopify`) | ecommerce | cloud | FULL | `shopify` | oauth2 | unknown | [2026-12-21](https://shopify.dev/docs/api/usage/access-scopes) |
| Shopify POS (`shopify_pos`) | pos, retail | cloud | FULL | none | oauth2 | unknown | [2026-12-22](https://shopify.dev/docs/api/admin-graphql/latest/queries/orders) |
| Slack (`slack`) | communication, messaging | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-22](https://docs.slack.dev/reference/methods/conversations.history) |
| Smartsheet (`smartsheet`) | project_management, productivity | cloud | PARTIAL | none | bearer_token | unknown | [2026-12-22](https://developers.smartsheet.com/api/smartsheet/introduction) |
| Snapchat Ads (`snapchat_ads`) | advertising | cloud | FULL | none | oauth2 | unknown | [2026-12-21](https://developers.snap.com/marketing-api/Ads-API/overview) |
| Snowflake (`snowflake`) | data_warehouse | cloud | NONE | none | unknown | unknown | [2026-12-22](https://docs.snowflake.com/en/developer-guide/sql-api/authenticating) |
| SQLite (`sqlite`) | database | desktop | NONE | none | unknown | unknown | [2026-12-22](https://www.sqlite.org/about.html) |
| Square (`square`) | payments, pos | cloud | FULL | none | oauth2, bearer_token | yes | [2026-12-21](https://developer.squareup.com/reference/square) |
| Square Point of Sale (`square_pos`) | pos, retail | cloud | PARTIAL | none | oauth2, bearer_token | yes | [2026-12-22](https://developer.squareup.com/reference/square/orders-api/search-orders) |
| Squarespace Commerce (`squarespace_commerce`) | ecommerce | cloud | PARTIAL | none | api_key, oauth2 | yes | [2026-12-21](https://developers.squarespace.com/commerce-apis/orders) |
| Stripe (`stripe`) | payments | cloud | FULL | `stripe` | api_key | yes | [2026-12-21](https://docs.stripe.com/api/events.md) |
| SurveyMonkey (`surveymonkey`) | productivity, marketing | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Taboola (`taboola`) | advertising | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| TallyPrime (`tally_prime`) | accounting, erp | desktop | NONE | none | unknown | unknown | [2026-12-21](https://help.tallysolutions.com/xml-integration/) |
| TikTok Ads (`tiktok_ads`) | advertising | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Toast (`toast`) | pos, hospitality | cloud | PARTIAL | none | unknown | unknown | [2026-12-22](https://doc.toasttab.com/doc/devguide/apiOverview.html) |
| Todoist (`todoist`) | project_management, productivity | cloud | FULL | none | bearer_token | unknown | [2026-12-22](https://developer.todoist.com/api/v1/sync/overview.md) |
| Toggl Track (`toggl_track`) | project_management | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Trello (`trello`) | project_management | cloud | FULL | none | api_key, oauth2 | yes | [2026-12-21](https://developer.atlassian.com/cloud/trello/rest/api-group-cards/) |
| Twilio (`twilio`) | telephony, messaging | cloud | FULL | none | basic | yes | [2026-12-22](https://www.twilio.com/docs/voice/api/call-resource) |
| Twilio SendGrid (`sendgrid`) | email | cloud | PARTIAL | none | api_key | unknown | [2026-12-21](https://www.twilio.com/docs/sendgrid/api-reference/email-activity) |
| Typeform (`typeform`) | productivity, marketing | cloud | PARTIAL | none | unknown | unknown | [2026-12-22](https://www.typeform.com/developers/responses/reference/retrieve-responses/) |
| Unicommerce (`unicommerce`) | ecommerce, logistics | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Vyapar (`vyapar`) | accounting | hybrid | NONE | none | unknown | unknown | [2026-12-21](https://vyaparapp.in/) |
| WATI (`wati`) | messaging, marketing | cloud | PARTIAL | none | bearer_token | yes | [2026-12-21](https://docs.wati.io/reference/introduction) |
| WebEngage (`webengage`) | marketing, messaging | cloud | NONE | none | bearer_token | unknown | [2026-12-21](https://docs.webengage.com/docs/rest-api-on-site-survey) |
| WhatsApp Business Platform (`whatsapp_business_cloud`) | messaging | cloud | EVENTS_ONLY | none | bearer_token | yes | [2026-12-21](https://developers.facebook.com/docs/whatsapp/cloud-api) |
| Wix Stores (`wix_stores`) | ecommerce | cloud | PARTIAL | none | unknown | yes | [2026-12-21](https://dev.wix.com/docs/rest/business-solutions/stores/) |
| Wodify (`wodify`) | fitness, vertical_saas | cloud | EXPORT_ONLY | none | unknown | unknown | hypothesis |
| WooCommerce (`woocommerce`) | ecommerce | self_hosted | FULL | `woocommerce` | api_key_pair | yes | [2026-12-21](https://woocommerce.github.io/woocommerce-rest-api-docs/) |
| Workday (`workday`) | hr, payroll, erp | cloud | PARTIAL | none | unknown | unknown | hypothesis |
| Wrike (`wrike`) | project_management | cloud | PARTIAL | none | oauth2, bearer_token | yes | [2026-12-22](https://developers.wrike.com/api/v4/tasks/) |
| X Ads (`x_ads`) | advertising | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Xero (`xero`) | accounting | cloud | PARTIAL | `xero` | oauth2 | unknown | [2026-12-21](https://github.com/XeroAPI/Xero-OpenAPI/blob/master/xero_accounting.yaml) |
| YouTube Analytics (`youtube_analytics`) | analytics, marketing | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://developers.google.com/youtube/reporting/v1/reports) |
| Zendesk (`zendesk`) | support | cloud | FULL | `zendesk` | oauth2, basic | unknown | [2026-12-21](https://developer.zendesk.com/api-reference/ticketing/ticket-management/incremental_exports/) |
| Zendesk Sell (`zendesk_sell`) | crm | cloud | PARTIAL | none | oauth2, bearer_token | unknown | [2026-12-21](https://developer.zendesk.com/api-reference/sales-crm/introduction/) |
| Zenoti (`zenoti`) | vertical_saas, clinic | cloud | PARTIAL | none | api_key, bearer_token | unknown | [2026-12-22](https://docs.zenoti.com/docs/authentication.md) |
| Zoho Analytics (`zoho_analytics`) | analytics | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-22](https://www.zoho.com/analytics/api/v2/bulk-api/export-data.html) |
| Zoho Books (`zoho_books`) | accounting | cloud | FULL | `zoho_books` | oauth2 | unknown | [2026-12-21](https://www.zoho.com/books/api/v3/introduction/) |
| Zoho CRM (`zoho_crm`) | crm | cloud | FULL | `zoho_crm` | oauth2 | yes | [2026-12-21](https://www.zoho.com/crm/developer/docs/api/v8/get-records.html) |
| Zoho Desk (`zoho_desk`) | support | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |
| Zoho Inventory (`zoho_inventory`) | erp, retail | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-22](https://www.zoho.com/inventory/api/v1/invoices/) |
| Zoho Invoice (`zoho_invoice`) | accounting | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-22](https://www.zoho.com/invoice/api/v3/invoices/) |
| Zoho People (`zoho_people`) | hr | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-21](https://www.zoho.com/people/api/overview.html) |
| Zoho Projects (`zoho_projects`) | project_management | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-22](https://projects.zoho.com/api-docs) |
| Zoom (`zoom`) | communication | cloud | PARTIAL | none | oauth2 | unknown | [2026-12-22](https://developers.zoom.us/docs/api/meetings/) |
