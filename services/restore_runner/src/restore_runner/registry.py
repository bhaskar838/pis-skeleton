"""The restore sandbox's registry (``DCS_SANDBOX_REGISTRY=restore_runner.registry:registry``, ADR-0034): SQL dumps
only. Every other family stays in the main parse sandbox."""

from __future__ import annotations

from parse_worker.formats.registry import Registry
from restore_runner.parser import RestoreParser


def registry() -> Registry:
    return Registry([RestoreParser()])
