"""The parse-docs sandbox's registry (``DCS_SANDBOX_REGISTRY=parse_docs.registry:registry``, ADR-0028, ADR-0030):
documents and images only. Every other family stays in the main parse sandbox."""

from __future__ import annotations

from parse_docs.images import ImagesParser
from parse_docs.parser import DocumentsParser
from parse_worker.formats.registry import Registry


def registry() -> Registry:
    return Registry([DocumentsParser(), ImagesParser()])
