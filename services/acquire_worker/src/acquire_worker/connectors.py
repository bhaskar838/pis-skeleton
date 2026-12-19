"""The connectors this worker ships (ADR-0117): Python packages that name their class under the entry point group
``dcs.connectors`` (``razorpay = "dcs_connector_razorpay:Razorpay"``), installed in the worker's image.

Each is checked when the worker starts: the entry's name is the connector's ``id``, its ``spec()`` keeps to Connector
Spec v1 and names that ID and version. A worker that cannot load one refuses to start rather than run without it.
``spec_sha256`` is over the spec's canonical JSON: the worker records each version in ``connector_version`` and a
version released with another spec stops it (a changed spec is a new version).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from importlib.metadata import EntryPoint, entry_points

import requests

from dcs_connector_sdk.rest import RestConnector
from dcs_contracts.connector_spec import ConnectorSpec

ENTRY_POINTS = "dcs.connectors"


class ConnectorLoadError(Exception):
    """A connector the image ships cannot be used: its entry or its spec is wrong."""


def spec_sha256(spec: ConnectorSpec) -> str:
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class Shipped:
    cls: type[RestConnector]
    spec: ConnectorSpec
    sha256: str

    @property
    def id(self) -> str:
        return self.cls.id

    @property
    def version(self) -> str:
        return self.cls.version


class ConnectorRegistry:
    def __init__(self, classes: Mapping[str, type[RestConnector]]) -> None:
        self._shipped: dict[str, Shipped] = {}
        for name, cls in classes.items():
            if not (isinstance(cls, type) and issubclass(cls, RestConnector)):
                raise ConnectorLoadError(f"connector {name}: not a RestConnector")
            if getattr(cls, "id", None) != name:
                raise ConnectorLoadError(f"connector {name}: its class names another ID")
            try:
                spec = cls(
                    session=requests.Session()
                ).spec()  # a plain session: reading a spec reaches nobody
            except (OSError, ValueError) as exc:  # ConnectorSpecError is a ValueError
                raise ConnectorLoadError(f"connector {name}: {type(exc).__name__}: {exc}") from None
            self._shipped[name] = Shipped(cls, spec, spec_sha256(spec))

    def get(self, connector_id: str | None) -> Shipped | None:
        return None if connector_id is None else self._shipped.get(connector_id)

    def shipped(self) -> list[Shipped]:
        return sorted(self._shipped.values(), key=lambda s: s.id)

    def __len__(self) -> int:
        return len(self._shipped)


def load_connectors(found: Iterable[EntryPoint] | None = None) -> ConnectorRegistry:
    """The image's connectors, from their entry points (``found``: tests pass their own)."""
    classes: dict[str, type[RestConnector]] = {}
    for ep in entry_points(group=ENTRY_POINTS) if found is None else found:
        if ep.name in classes:
            raise ConnectorLoadError(f"connector {ep.name}: two entry points")
        try:
            classes[ep.name] = ep.load()
        except (ImportError, AttributeError) as exc:
            raise ConnectorLoadError(f"connector {ep.name}: {type(exc).__name__}") from None
    return ConnectorRegistry(classes)
