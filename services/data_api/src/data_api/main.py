"""data-api application: tenant introspection (Phase 0), the raw registry's datasets (Phase 1), the business model
in core and the review items (Phase 2)."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import text

from data_api.bronze import BronzeReader, build_client
from data_api.deps import DataState, RequestTenant, StateDep, TenantDep, get_state, principal, tenant_context
from data_api.routers import core, datasets, documents, drp, dsl, insights, mappings, results, reviews, tps
from data_api.settings import DataSettings, get_settings
from data_api.tenancy import ControlReader, TenantPools, tenant_schemas, vault_password_resolver
from dcs_common.auth import JwksCache, TokenValidator
from dcs_common.logging import configure_logging
from dcs_common.problem import PROBLEM_RESPONSES
from dcs_common.telemetry import setup_telemetry
from dcs_common.web import install_common
from dcs_vault import AwsKmsKeyService, KeyService, LocalKeyService, Vault

__all__ = [
    "DataState",
    "RequestTenant",
    "StateDep",
    "TenantDep",
    "build_state",
    "create_app",
    "get_state",
    "principal",
    "tenant_context",
]


def build_state(settings: DataSettings) -> DataState:
    keys: KeyService
    if settings.key_service == "aws":
        keys = AwsKmsKeyService.from_region(settings.aws_region)
    else:
        keys = LocalKeyService(
            base64.b64decode(settings.local_master_key.get_secret_value()), Path(settings.local_key_dir)
        )
    reader = ControlReader(settings.control_reader_url.get_secret_value())
    pools = TenantPools(
        settings.tenant_db_host,
        settings.tenant_db_port,
        vault_password_resolver(reader, Vault(keys)),
        pool_size=settings.tenant_pool_size,
        max_pools=settings.max_tenant_pools,
    )
    bronze = BronzeReader(
        build_client(
            settings.s3_endpoint,
            settings.s3_access_key.get_secret_value(),
            settings.s3_secret_key.get_secret_value(),
            settings.aws_region,
        ),
        settings.s3_bucket,
        cache_bytes=settings.bronze_cache_mb << 20,
    )
    return DataState(settings, TokenValidator(settings.issuers(), JwksCache()), reader, pools, bronze=bronze)


# ---------------------------------------------------------------------------------------- routes
class TenantInfo(BaseModel):
    tenant_id: str
    database: str
    db_user: str
    cbm_version: str | None
    schemas: list[str]


def create_app(settings: DataSettings | None = None, state: DataState | None = None) -> FastAPI:
    settings = settings or get_settings()
    app_state = state or build_state(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await app_state.close()

    app = FastAPI(title="DCS-PIS data-api", version="0.0.1", lifespan=lifespan)
    app.state.dcs = app_state
    install_common(app, hsts=True)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["Authorization", "Content-Type", "X-DCS-Org", "Idempotency-Key"],
    )

    @app.get(
        "/v1/tenant",
        response_model=TenantInfo,
        responses=PROBLEM_RESPONSES,
        tags=["tenant"],
        summary="The tenant database behind the active org (proves TenantContext routing)",
    )
    async def tenant_info(t: TenantDep, s: StateDep) -> TenantInfo:
        t.require("org:read")
        async with s.pools.connect(t.tenant) as conn:
            db, user = (await conn.execute(text("SELECT current_database(), current_user"))).one()
            t.tenant.assert_database(db)
            schemas = await tenant_schemas(conn)
        return TenantInfo(
            tenant_id=t.tenant.tenant_id,
            database=db,
            db_user=user,
            cbm_version=t.cbm_version,
            schemas=[x for x in schemas if x != "public"],
        )

    app.include_router(datasets.router)
    app.include_router(documents.router)
    app.include_router(core.router)
    app.include_router(reviews.router)
    app.include_router(drp.router)
    app.include_router(mappings.router)
    app.include_router(dsl.router)
    app.include_router(tps.router)
    app.include_router(results.router)
    app.include_router(insights.router)
    return app


def build() -> FastAPI:
    settings = get_settings()
    configure_logging("data-api", settings.log_level)
    app = create_app(settings)
    setup_telemetry(settings, "data-api", app)
    return app


def run() -> None:
    uvicorn.run("data_api.main:build", factory=True, host="0.0.0.0", port=8000, proxy_headers=True)  # noqa: S104


if __name__ == "__main__":
    run()
