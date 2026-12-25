"""The connectors this worker ships (ADR-0117): Python packages that name their class under the entry point group
``dcs.connectors`` (``razorpay = "dcs_connector_razorpay:Razorpay"``) or, for a database engine (ADR-0154),
``dcs.database_connectors``, installed in the worker's image.

Each is checked when the worker starts: the entry's name is the connector's ``id``, its ``spec()`` keeps to the
Connector Spec and names that ID and version, and it has a ``database`` block exactly when it is a database's. A
worker that cannot load one refuses to start rather than run without it.
``spec_sha256`` is over the spec's canonical JSON: the worker records each version in ``connector_version`` and a
version released with another spec stops it (a changed spec is a new version).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from importlib.metadata import EntryPoint, entry_points
from typing import Any

import requests

from dcs_connector_sdk.rest import RestConnector
from dcs_connector_sdk.sql.base import TableConnector, Target
from dcs_connector_sdk.sql.warehouse import Warehouse
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import ConnectorSpec, is_database, on_the_machine

ENTRY_POINTS = "dcs.connectors"
DATABASE_ENTRY_POINTS = "dcs.database_connectors"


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


@dataclass(frozen=True)
class ShippedDatabase:
    cls: type[TableConnector]
    spec: ConnectorSpec
    sha256: str

    @property
    def id(self) -> str:
        return self.cls.id

    @property
    def version(self) -> str:
        return self.cls.version


def over_https(shipped: Shipped | ShippedDatabase) -> type[RestConnector] | type[Warehouse] | None:
    """The connector's class when it asks over HTTPS, through a session behind the egress guard: an API's, a
    warehouse's (ADR-0173). None: a database's own driver connects."""
    if isinstance(shipped, Shipped):
        return shipped.cls
    return shipped.cls if issubclass(shipped.cls, Warehouse) else None


def _nowhere(cfg: ResolvedConfig) -> AbstractContextManager[Target]:
    raise AssertionError("reading a spec reaches nobody")


class ConnectorRegistry:
    def __init__(
        self,
        classes: Mapping[str, type[RestConnector]],
        databases: Mapping[str, type[TableConnector]] | None = None,
    ) -> None:
        self._shipped: dict[str, Shipped] = {}
        self._databases: dict[str, ShippedDatabase] = {}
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
            if is_database(spec):
                raise ConnectorLoadError(f"connector {name}: a database's spec on an API's connector")
            self._shipped[name] = Shipped(cls, spec, spec_sha256(spec))
        for name, engine in (databases or {}).items():
            if not (isinstance(engine, type) and issubclass(engine, TableConnector)):
                raise ConnectorLoadError(f"connector {name}: not a TableConnector")
            if getattr(engine, "id", None) != name:
                raise ConnectorLoadError(f"connector {name}: its class names another ID")
            if name in self._shipped:
                raise ConnectorLoadError(f"connector {name}: an API's and a database's")
            try:
                spec = (
                    engine(requests.Session()) if issubclass(engine, Warehouse) else engine(_nowhere)
                ).spec()
            except (OSError, ValueError) as exc:
                raise ConnectorLoadError(f"connector {name}: {type(exc).__name__}: {exc}") from None
            self._databases[name] = ShippedDatabase(engine, spec, spec_sha256(spec))

    def get(self, connector_id: str | None) -> Shipped | None:
        """An API's connector."""
        return None if connector_id is None else self._shipped.get(connector_id)

    def database(self, connector_id: str | None) -> ShippedDatabase | None:
        return None if connector_id is None else self._databases.get(connector_id)

    def of(self, channel: str, connector_id: str | None) -> Shipped | ShippedDatabase | None:
        """The connector a source of ``channel`` names: an API's never drives a database source, nor the reverse; and
        what only the Bridge reaches is no source of DCS's own to read (ADR-0180)."""
        if channel == "database":
            found = self.database(connector_id)
            return None if found is None or on_the_machine(found.spec) else found
        return self.get(connector_id) if channel == "api" else None

    def shipped(self) -> list[Shipped | ShippedDatabase]:
        return sorted([*self._shipped.values(), *self._databases.values()], key=lambda s: s.id)

    def __len__(self) -> int:
        return len(self._shipped) + len(self._databases)


def load_connectors(
    found: Iterable[EntryPoint] | None = None, databases: Iterable[EntryPoint] | None = None
) -> ConnectorRegistry:
    """The image's connectors, from their entry points (``found``, ``databases``: tests pass their own)."""
    if found is None and databases is None:
        found, databases = entry_points(group=ENTRY_POINTS), entry_points(group=DATABASE_ENTRY_POINTS)
    return ConnectorRegistry(_classes(found or ()), _classes(databases or ()))


def _classes(found: Iterable[EntryPoint]) -> dict[str, type[Any]]:
    classes: dict[str, type[Any]] = {}
    for ep in found:
        if ep.name in classes:
            raise ConnectorLoadError(f"connector {ep.name}: two entry points")
        try:
            classes[ep.name] = ep.load()
        except (ImportError, AttributeError) as exc:
            raise ConnectorLoadError(f"connector {ep.name}: {type(exc).__name__}") from None
    return classes
