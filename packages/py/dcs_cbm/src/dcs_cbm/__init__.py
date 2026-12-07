"""Canonical Business Model (SPEC §6.3) and tenant database migrations (SPEC §11.2).

The CBM is code (ADR-0041): entities in ``dcs_cbm.entities``, the framework in ``dcs_cbm.model``, and
``python -m dcs_cbm.codegen`` writes the tenant migrations for ``core``, ``core_quarantine`` and ``engine_api_v1``,
the field dictionary and the TypeScript types from them.
"""

from dcs_cbm.migrate import CBM_VERSION, TENANT_SCHEMAS, downgrade_tenant, upgrade_tenant

__all__ = ["CBM_VERSION", "TENANT_SCHEMAS", "downgrade_tenant", "upgrade_tenant"]
