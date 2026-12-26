# DCS-PIS — single entry point (SPEC §4.1 Monorepo, §17.11).
# Windows: install GNU make (`winget install ezwinports.make`) and run from Git Bash.

SHELL := bash
.ONESHELL:
.DEFAULT_GOAL := help
UV ?= uv
PNPM ?= pnpm
COMPOSE ?= docker compose
PYTEST := $(UV) run pytest -p no:cacheprovider

.PHONY: help env install dev up office down reset seed tools logs ps test test-unit test-integration test-isolation test-e2e test-perf \
        test-web test-go lint lint-go fmt typecheck codegen gate sbom scan model

help: ## Show targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

env: ## Create .env with random local secrets (never overwrites; appends keys new in .env.example)
	python scripts/gen_env.py

install: ## Install Python (uv) and Node (pnpm) dependencies
	$(UV) sync
	$(PNPM) install

# ------------------------------------------------------------------------------------------- stack
dev: env ## Boot the whole local stack (builds images), wait until healthy
	mkdir -p apps/keycloak-theme/dist_keycloak
	$(COMPOSE) up -d --build --wait
	@echo "web http://localhost:3000 · admin http://localhost:3001 · keycloak http://keycloak.localhost:8080"
	@echo "mailpit http://localhost:8025 · temporal http://localhost:8088 · grafana http://localhost:3002"

up: dev ## Alias of dev

dev-heavy: dev ## Also the heavy services: the parse-docs sandbox and its worker (documents, ADR-0028; ~3 GB image)
	$(COMPOSE) --profile heavy up -d --build --wait parse-docs parse-docs-worker

office: ## Beside the stack: a computer with Tally and DCS Bridge, and a shop's database behind an SSH server (tests/e2e/office)
	$(COMPOSE) -f docker-compose.yml -f tests/e2e/office/compose.yml up -d --build --wait office-pc office-door acquire-worker

down: ## Stop the stack (keeps data)
	$(COMPOSE) down

reset: ## Stop the stack and DELETE all local data volumes
	$(COMPOSE) down -v --remove-orphans

seed: ## Seed local data (feature flags, demo staff note)
	$(COMPOSE) run --rm control-api python -m control_api.seed

tools: ## Build the reference tools, push them to the dev registry and print their digests for M-09 (ADR-0085)
	bash scripts/push_tools.sh

logs: ## Tail service logs
	$(COMPOSE) logs -f --tail=100

ps: ## Service status
	$(COMPOSE) ps

# ------------------------------------------------------------------------------------------- tests
test: lint typecheck test-unit test-integration test-isolation test-web test-go ## Everything CI runs (except e2e)

model: ## Fetch the pinned embedding model into ~/.cache/dcs/models (mapping worker tests and benchmark, ADR-0060)
	$(UV) run python -m mapping_worker.embeddings

test-unit: model ## Python unit tests with per-package coverage thresholds (SPEC §14.3)
	$(PYTEST) packages/py/dcs_authz -q --cov=dcs_authz --cov-branch --cov-fail-under=95
	$(PYTEST) packages/py/dcs_vault -q --cov=dcs_vault --cov-branch --cov-fail-under=95
	$(PYTEST) packages/py/dcs_common -q --cov=dcs_common --cov-branch --cov-fail-under=90
	$(PYTEST) packages/py/dcs_contracts -q --cov=dcs_contracts --cov-branch --cov-fail-under=95
	$(PYTEST) packages/py/dcs_tool_sdk -q -m "not integration" --cov=dcs_tool_sdk --cov-branch --cov-fail-under=95
	$(PYTEST) packages/py/dcs_connector_sdk -q -m "not integration" --cov=dcs_connector_sdk --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/razorpay -q --cov=dcs_connector_razorpay --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/hubspot -q --cov=dcs_connector_hubspot --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/zoho_crm -q --cov=dcs_connector_zoho_crm --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/pipedrive -q --cov=dcs_connector_pipedrive --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/salesforce -q --cov=dcs_connector_salesforce --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/freshsales -q --cov=dcs_connector_freshsales --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/leadsquared -q --cov=dcs_connector_leadsquared --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/quickbooks_online -q --cov=dcs_connector_quickbooks_online --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/xero -q --cov=dcs_connector_xero --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/zoho_books -q --cov=dcs_connector_zoho_books --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/odoo -q --cov=dcs_connector_odoo --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/stripe -q --cov=dcs_connector_stripe --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/paypal -q --cov=dcs_connector_paypal --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/shopify -q --cov=dcs_connector_shopify --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/woocommerce -q --cov=dcs_connector_woocommerce --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/amazon_seller -q --cov=dcs_connector_amazon_seller --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/google_ads -q --cov=dcs_connector_google_ads --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/meta_ads -q --cov=dcs_connector_meta_ads --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/linkedin_ads -q --cov=dcs_connector_linkedin_ads --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/google_analytics_4 -q --cov=dcs_connector_google_analytics_4 --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/google_search_console -q --cov=dcs_connector_google_search_console --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/mailchimp -q --cov=dcs_connector_mailchimp --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/klaviyo -q --cov=dcs_connector_klaviyo --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/freshdesk -q --cov=dcs_connector_freshdesk --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/zendesk -q --cov=dcs_connector_zendesk --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/google_drive -q --cov=dcs_connector_google_drive --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/onedrive -q --cov=dcs_connector_onedrive --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/dropbox -q --cov=dcs_connector_dropbox --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/postgres -q -m "not integration" --cov=dcs_connector_postgres --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/mysql -q -m "not integration" --cov=dcs_connector_mysql --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/mariadb -q -m "not integration" --cov=dcs_connector_mariadb --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/mongodb -q -m "not integration" --cov=dcs_connector_mongodb --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/bigquery -q --cov=dcs_connector_bigquery --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/snowflake -q --cov=dcs_connector_snowflake --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/oracle -q -m "not integration" --cov=dcs_connector_oracle --cov-branch --cov-fail-under=95
	$(PYTEST) connectors/mssql -q -m "not integration" --cov=dcs_connector_mssql --cov-branch --cov-fail-under=95
	$(PYTEST) engine/reference_tools -q -m "not integration"
	$(PYTEST) packages/py/dcs_cbm -q --cov=dcs_cbm --cov-branch --cov-fail-under=95
	$(PYTEST) packages/py/dcs_dsl -q -m "not integration" --cov=dcs_dsl --cov-branch --cov-fail-under=95
	$(PYTEST) packages/py/dcs_transform -q -m "not integration" --cov=dcs_transform.compiler --cov=dcs_transform.ids --cov=dcs_transform.duck --cov-branch --cov-fail-under=95
	$(PYTEST) packages/py/dcs_model_gateway -q --cov=dcs_model_gateway --cov-branch --cov-fail-under=95
	$(PYTEST) services/mapping_worker -q -m "not integration" --cov=mapping_worker --cov-branch --cov-fail-under=95
	$(PYTEST) services/sandbox_launcher -q -m "not integration" --cov=sandbox_launcher --cov-branch --cov-fail-under=95
	$(PYTEST) services/tool_runner -q -m "not integration" --cov=tool_runner.plan --cov=tool_runner.outputs --cov=tool_runner.launcher --cov-branch --cov-fail-under=95
	$(PYTEST) services/acquire_worker -q -m "not integration" --cov=acquire_worker.egress --cov=acquire_worker.sync --cov=acquire_worker.sources --cov=acquire_worker.connectors --cov=acquire_worker.contracts --cov-branch --cov-fail-under=95
	$(PYTEST) services -q -m "not integration"
	$(PYTEST) tests/corpus -q
	$(PYTEST) tests/mapping_benchmark -q
	$(PYTEST) tests/security -q
	$(PYTEST) tests/tool_fixtures -q -m "not integration"
	$(PYTEST) tests/connector_bronze -q
	$(PYTEST) tests/connector_contract -q
	$(PYTEST) tests/connector_templates -q -m "not integration"

test-integration: model ## Service integration tests (Docker required: testcontainers)
	$(PYTEST) services -q -W ignore::DeprecationWarning \
	  --cov=control_api --cov=data_api --cov=realtime_gw --cov=parse_worker --cov=parse_sandbox --cov=parse_docs --cov=restore_runner \
	  --cov=mail_in --cov=sftp_gateway --cov=transform_worker --cov=mapping_worker --cov=sandbox_launcher --cov=tool_runner --cov=acquire_worker --cov-branch --cov-fail-under=80
	$(PYTEST) packages/py/dcs_dsl -q -m integration
	$(PYTEST) packages/py/dcs_tool_sdk -q -m integration
	$(PYTEST) engine/reference_tools -q --cov=ref_tools --cov-branch --cov-fail-under=95
	$(PYTEST) tests/tool_fixtures -q -m integration
	$(PYTEST) tests/connector_templates -q -m integration
	$(PYTEST) connectors/postgres -q -m integration -W ignore::DeprecationWarning
	$(PYTEST) connectors/mysql -q -m integration -W ignore::DeprecationWarning
	$(PYTEST) connectors/mariadb -q -m integration -W ignore::DeprecationWarning
	$(PYTEST) connectors/mongodb -q -m integration -W ignore::DeprecationWarning
	$(PYTEST) connectors/oracle -q -m integration -W ignore::DeprecationWarning
	$(PYTEST) connectors/mssql -q -m integration -W ignore::DeprecationWarning
	$(PYTEST) tests/bridge -q -m integration -W ignore::DeprecationWarning
	$(PYTEST) packages/py/dcs_transform -q -W ignore::DeprecationWarning --cov=dcs_transform --cov-branch --cov-fail-under=95

test-isolation: ## Generated cross-tenant access tests (blocking)
	$(PYTEST) tests/isolation -q -W ignore::DeprecationWarning

test-web: ## Frontend unit tests
	$(PNPM) -r --if-present test

test-go: ## Go tests with the race detector (the Bridge Protocol, relay and agent; ADR-0157)
	bash scripts/go.sh test

test-e2e: ## Playwright against a fresh compose stack (`make reset dev-heavy office` first: the staff journey is a first login, PDFs need parse-docs)
	set -a; . ./.env; set +a; E2E_STAFF_PASSWORD="$$DCS_KC_STAFF_PASSWORD" $(PNPM) --filter @dcs/e2e e2e

test-perf: ## P1-T15 timings and resumable 2 GiB upload, P2-T16 the live dry run, against the compose stack (run beside it; writes tests/perf/results/)
	$(PNPM) --filter @dcs/perf perf

# ------------------------------------------------------------------------------------------- quality
lint: lint-go ## ruff + import-linter + eslint, and Go's
	$(UV) run ruff check packages services engine connectors tests conftest.py
	$(UV) run ruff format --check packages services engine connectors tests conftest.py
	$(UV) run lint-imports
	$(PNPM) -r --if-present lint

lint-go: ## The Bridge Protocol's checks, golangci-lint, known vulnerabilities and licences (ADR-0157)
	bash scripts/go.sh check
	bash scripts/go.sh lint
	bash scripts/go.sh vuln
	bash scripts/go.sh licences

fmt: ## Auto-format
	$(UV) run ruff format packages services engine connectors tests conftest.py
	$(UV) run ruff check --fix packages services engine connectors tests conftest.py
	$(PNPM) -r --if-present format

typecheck: ## mypy --strict + tsc --noEmit
	$(UV) run mypy -p dcs_common -p dcs_authz -p dcs_vault -p dcs_cbm -p dcs_dsl -p dcs_transform -p dcs_model_gateway -p dcs_contracts -p dcs_tool_sdk -p dcs_connector_sdk -p ref_tools -p sandbox_launcher -p tool_runner -p control_api -p data_api -p realtime_gw -p parse_worker -p parse_sandbox -p parse_docs -p restore_runner -p mail_in -p sftp_gateway -p transform_worker -p mapping_worker -p acquire_worker -p dcs_connector_razorpay -p dcs_connector_hubspot -p dcs_connector_zoho_crm -p dcs_connector_pipedrive -p dcs_connector_salesforce -p dcs_connector_freshsales -p dcs_connector_leadsquared -p dcs_connector_quickbooks_online -p dcs_connector_xero -p dcs_connector_zoho_books -p dcs_connector_odoo -p dcs_connector_stripe -p dcs_connector_paypal -p dcs_connector_shopify -p dcs_connector_woocommerce -p dcs_connector_amazon_seller -p dcs_connector_google_ads -p dcs_connector_meta_ads -p dcs_connector_linkedin_ads -p dcs_connector_google_analytics_4 -p dcs_connector_google_search_console -p dcs_connector_mailchimp -p dcs_connector_klaviyo -p dcs_connector_freshdesk -p dcs_connector_zendesk -p dcs_connector_google_drive -p dcs_connector_onedrive -p dcs_connector_dropbox -p dcs_connector_postgres -p dcs_connector_mysql -p dcs_connector_mariadb -p dcs_connector_mongodb -p dcs_connector_bigquery -p dcs_connector_snowflake -p dcs_connector_oracle -p dcs_connector_mssql
	$(PNPM) -r --if-present typecheck

codegen: ## Copy contracts into dcs_contracts, regenerate the Bridge Protocol's code and the relay's defaults, the CBM outputs, the catalog's coverage doc, OpenAPI specs and the TS client
	bash scripts/go.sh codegen
	$(UV) run python scripts/sync_contracts.py
	$(UV) run python -m dcs_cbm.codegen
	$(UV) run python scripts/catalog_coverage.py
	$(UV) run python scripts/bridge_settings.py
	$(UV) run python scripts/export_openapi.py
	$(PNPM) --filter @dcs/api-client generate

# ------------------------------------------------------------------------------------------- gates
gate: ## Run the phase gate suites: make gate PHASE=0
	@test -n "$(PHASE)" || (echo "usage: make gate PHASE=N" && exit 1)
	$(MAKE) test
	@echo "Fill docs/phases/PHASE_$(PHASE)_GATE.md with the evidence above (template: SPEC §17.10)."

sbom: ## SBOM for the Python image (needs syft)
	syft dcs-pis/python:local -o cyclonedx-json > sbom-python.json

scan: ## Vulnerability + secret scans (needs trivy, gitleaks)
	trivy fs --severity CRITICAL --exit-code 1 .
	gitleaks detect --no-banner --redact
