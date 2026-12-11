"""Compile accepted Mapping Specs and load Bronze into the tenant's core (SPEC §6.4, §6.5; plan D7, D9).

``compile_spec`` turns a spec into one DuckDB query per entity (ADR-0046), ``prepare`` and ``load`` write the result
into ``core`` and ``core_quarantine`` (``prepare_document`` compiles a document that is not a version yet,
ADR-0072), ``dry_run`` runs it over ``sample`` rows and checks the result (ADR-0062), and ``core_id`` is the
deterministic ID of a source record (ADR-0045). ``drp`` builds the Data Readiness Profile from core
and keeps its snapshots (ADR-0070). ``tps`` keeps the tenant's Tenant Pipeline
Spec versions and ``replay`` rebuilds core from Bronze with one (ADR-0068). ``protect`` encrypts secret fields and
pseudonymises employees with the tenant's ``Keys`` (§8.6, ADR-0069). Nothing here calls a model (plan D4:
import-linter keeps it so).
"""

from dcs_transform.compiler import CompiledSpec, EntityPlan, TransformError, compile_spec
from dcs_transform.dry_run import DryRun, dry_run, rows_in, sample
from dcs_transform.ids import core_id
from dcs_transform.loader import UNSAVED, EntityResult, LoadResult, Prepared, load, prepare, prepare_document
from dcs_transform.protect import Keys, derive_keys

__all__ = [
    "UNSAVED",
    "CompiledSpec",
    "DryRun",
    "EntityPlan",
    "EntityResult",
    "Keys",
    "LoadResult",
    "Prepared",
    "TransformError",
    "compile_spec",
    "core_id",
    "derive_keys",
    "dry_run",
    "load",
    "prepare",
    "prepare_document",
    "rows_in",
    "sample",
]
