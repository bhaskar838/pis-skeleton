"""The tenant migrations install the helpers this package compiles against (ADR-0043, ADR-0044).

A released helper never changes its body: compiled specs call helpers by name, and a replay must give the same rows.
A new body gets a new name and a new tenant migration that installs it; the old helper stays for older specs.
"""

from __future__ import annotations

import importlib.util
import re
from importlib import resources
from types import ModuleType

from dcs_dsl import install, postgres

_NAME = re.compile(r'^CREATE OR REPLACE FUNCTION "mapping"\.(dsl_[a-z0-9_]+)\(')


def _revisions() -> list[ModuleType]:
    folder = resources.files("dcs_cbm") / "migrations" / "versions"
    modules: list[ModuleType] = []
    for path in sorted(str(p) for p in folder.iterdir() if re.fullmatch(r"[0-9]{4}_[a-z0-9_]+\.py", p.name)):
        spec = importlib.util.spec_from_file_location(f"_tenant_revision_{len(modules)}", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        modules.append(module)
    return modules


def _by_name(statements: tuple[str, ...]) -> dict[str, str]:
    named = {}
    for statement in statements:
        found = _NAME.match(statement)
        assert found, statement[:80]
        named[found.group(1)] = statement
    return named


def _installed() -> dict[str, str]:
    installed: dict[str, str] = {}
    for module in _revisions():
        for name, statement in _by_name(getattr(module, "DSL_HELPERS", ())).items():
            assert installed.setdefault(name, statement) == statement, (
                f"revision {module.revision} gives {name} a second body: a released helper keeps its body (ADR-0043)"
            )
    return installed


def test_the_migrations_install_the_current_helpers() -> None:
    installed = _installed()
    changed = sorted(n for n, s in _by_name(install(postgres("mapping"))).items() if installed.get(n) != s)
    assert not changed, (
        f"{', '.join(changed)}: not in the tenant migrations as compiled; a released helper keeps its body, so give a "
        "new body a new name and install it in a new tenant migration (ADR-0043)"
    )


def test_the_helpers_are_read_from_every_revision() -> None:
    assert [m.revision for m in _revisions()] == sorted(m.revision for m in _revisions())
    assert len(_installed()) == len(install(postgres("mapping")))
