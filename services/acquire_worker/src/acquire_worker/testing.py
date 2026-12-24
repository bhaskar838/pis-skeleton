"""Test helpers for the acquire worker: ``Shop``, a small connector, and sessions that replay cassettes.

``Shop`` has an incremental stream with a cursor (``orders``, offset-paged from ``updated_since``), a stream read
whole (``customers``) and one nobody chooses by default (``refunds``); ``me``, ``orders`` and ``customers`` build
the synthetic interactions a test replays. Its webhooks (ADR-0127) bring orders and refunds, signed in
``X-Shop-Signature``; ``shop_hook`` signs an event as the shop would. ``Replaying`` stands in for the egress guard's
session factory: each sync gets the SDK's retrying session answering from the same cassettes, and the policies the
worker asked for are kept for the test to read. ``Books`` reads a paired machine's accounts (ADR-0160 §7) and
``answered`` builds the machine's answer to it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar

import pyarrow as pa
import requests

from acquire_worker.bridge import Asking, BridgeFile
from acquire_worker.egress import EgressPolicy
from dcs_connector_sdk.cassette import Cassette, ReplayAdapter
from dcs_connector_sdk.rest import RestConnector, RestStream, default_session
from dcs_connector_sdk.testing import cassette, interaction
from dcs_connector_sdk.types import ResolvedConfig
from dcs_connector_sdk.webhooks import sign
from dcs_contracts.bridge.v1 import bridge_pb2 as pb

SHOP_KEY = "cassette-key"
AUTH = {"Authorization": f"Bearer {SHOP_KEY}"}
START = "1767225600"  # 2026-01-01 as the orders stream sends it
ORDERS: list[dict[str, Any]] = [
    {"id": "o1", "updated_at": "2026-02-01T08:00:00Z", "amount": 1200.50, "customer": {"city": "Pune"}},
    {"id": "o2", "updated_at": "2026-03-02T09:00:00Z", "amount": 80, "lines": [{"sku": "A"}, {"sku": "B"}]},
    {"id": "o3", "updated_at": "2026-03-05T00:00:00Z", "amount": "15"},
]
SHOP_SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "shop",
    "version": "1.0.0",
    "auth": [{"type": "api_key", "fields": [{"name": "api_key", "title": "API key", "secret": True}]}],
    "config_schema": {
        "type": "object",
        "properties": {"start_date": {"type": "string", "title": "Read data from", "format": "date"}},
        "required": ["start_date"],
        "additionalProperties": False,
    },
    "streams": [
        {
            "name": "orders",
            "title": "Orders",
            "primary_key": ["id"],
            "cursor_field": "updated_at",
            "default": True,
        },
        {
            "name": "customers",
            "title": "Customers",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": True,
        },
        {
            "name": "refunds",
            "title": "Refunds",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": False,
        },
    ],
    "rate_limit": {"strategy": "header_retry_after", "default_rps": 5, "scope": "credential"},
    "webhooks": {
        "streams": ["orders", "refunds"],
        "signature": {
            "scheme": "hmac_sha256_body",
            "header": "X-Shop-Signature",
            "encoding": "hex",
            "secret": "source",
        },
    },
}
HOOK_STREAMS = {"order": "orders", "refund": "refunds"}


class Shop(RestConnector):
    id = "shop"
    version = "1.0.0"
    BASE_URL = "https://api.shop.test"
    SPEC_DOC = SHOP_SPEC
    CHECK = ("/v1/me", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "orders": RestStream(
            "/v1/orders",
            "data",
            {"type": "offset", "limit": 2, "total_path": "total"},
            params={"updated_since": "{start}"},
            cursor_kind="datetime",
            param_format="unix",
        ),
        "customers": RestStream("/v1/customers", "data", "single_page"),
        "refunds": RestStream("/v1/refunds", "data", "single_page"),
    }

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return None

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        return {"Authorization": f"Bearer {cfg.credentials.get('api_key', '')}"}

    def webhook_records(self, event: Any) -> Iterator[tuple[str, Mapping[str, Any]]]:
        """``{"type": "order.updated", "order": {...}}``: the object its type names, of a stream with webhooks."""
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise ValueError("not a shop event")
        kind = event["type"].split(".", 1)[0]
        if kind not in HOOK_STREAMS:
            return
        found = event.get(kind)
        if not isinstance(found, dict):
            raise ValueError("an event without its object")
        yield HOOK_STREAMS[kind], found

    def webhook_time(self, event: Any) -> datetime:
        """``"at"``: when the shop says it happened, ISO 8601 with its offset."""
        at = event.get("at") if isinstance(event, dict) else None
        when = datetime.fromisoformat(at) if isinstance(at, str) else None
        if when is None or when.tzinfo is None:
            raise ValueError("an event without its time")
        return when


def shop_hook(event: Mapping[str, Any], secret: str) -> tuple[bytes, dict[str, str]]:
    """An event's body and the headers the shop sends it with, signed by ``secret``."""
    body = json.dumps(event, separators=(",", ":")).encode()
    signature = sign(SHOP_SPEC["webhooks"]["signature"], secret.encode(), body)
    return body, {"x-shop-signature": signature, "content-type": "application/json"}


def me(status: int = 200) -> dict[str, Any]:
    """The source's check."""
    return interaction("/v1/me", status=status, json={"id": "acct_1"}, request_headers=AUTH)


def orders(since: str = START, records: Sequence[Mapping[str, Any]] = ORDERS) -> list[dict[str, Any]]:
    """The orders stream from ``since``, two records a page."""
    pages = [list(records[i : i + 2]) for i in range(0, len(records), 2)] or [[]]
    return [
        interaction(
            "/v1/orders",
            {"updated_since": since, "offset": str(2 * n), "limit": "2"},
            json={"data": page, "total": len(records)},
            request_headers=AUTH,
        )
        for n, page in enumerate(pages)
    ]


def customers(*records: Mapping[str, Any]) -> dict[str, Any]:
    data = list(records) or [{"id": "c1", "name": "Asha"}]
    return interaction("/v1/customers", json={"data": data}, request_headers=AUTH)


def shop_cassette(*interactions: dict[str, Any]) -> Cassette:
    return cassette("shop", *interactions)


class Replaying:
    """A session factory answering from cassettes; ``policies``: the egress policy of each session asked for."""

    def __init__(self, *cassettes: Cassette, attempts: int = 2) -> None:
        self.replay = ReplayAdapter(*cassettes)
        self.attempts = attempts
        self.policies: list[EgressPolicy] = []

    def __call__(self, policy: EgressPolicy) -> requests.Session:
        self.policies.append(policy)
        session = default_session(max_attempts=self.attempts, backoff=0, max_delay_s=0)
        session.mount("https://", self.replay)
        session.mount("http://", self.replay)
        return session


@dataclass(frozen=True)
class Books:
    """A reader of one company's masters, by its alteration IDs."""

    adapter: str = "tally"
    version: str = "0.1.0"
    panel: tuple[str, ...] = ()

    def job(self, asking: Asking) -> pb.Job:
        company = pb.TallyCompanyRef(guid="guid-1", name=str(asking.settings["company"]))
        export = pb.ExportTally(company=company, masters=[pb.TALLY_MASTER_LEDGERS], months_per_export=1)
        if asking.state is not None:
            export.unless_unchanged.masters = asking.state["masters"]
        return pb.Job(export_tally=export)

    def files(self, finished: pb.JobFinished) -> list[BridgeFile]:
        names = {pb.TALLY_MASTER_LEDGERS: "ledgers.xml", pb.TALLY_MASTER_GROUPS: "groups.xml"}
        return [BridgeFile(p, names[p.tally_export.masters], "application/xml") for p in finished.parts]

    def remember(self, asking: Asking, asked: pb.Job, finished: pb.JobFinished) -> Mapping[str, Any] | None:
        if not finished.tally_exported.HasField("alteration_ids"):
            return None
        return {"masters": finished.tally_exported.alteration_ids.masters, "at": asking.now.isoformat()}


Pieces = list[tuple[bytes, str]]  # each as sent, and its compression


def answered(
    *documents: tuple[int, bytes],
    piece: int = 1000,
    outcome: int = pb.JOB_OUTCOME_SUCCEEDED,
    altered: int = 0,
) -> tuple[pb.JobFinished, Pieces]:
    """A machine's answer of ``(master, document)`` parts, cut into pieces of ``piece`` bytes, compressed by turns."""
    finished, pieces = pb.JobFinished(outcome=outcome), Pieces()  # type: ignore[arg-type]
    for master, document in documents:
        cuts = [document[at : at + piece] for at in range(0, len(document), piece)] or [b""]
        finished.parts.append(
            pb.Part(
                first_chunk=len(pieces),
                chunk_count=len(cuts),
                size_bytes=len(document),
                sha256=hashlib.sha256(document).digest(),
                tally_export=pb.TallyExportPart(masters=master),  # type: ignore[arg-type]
            )
        )
        for cut in cuts:
            packed = len(pieces) % 2 == 0
            pieces.append((pa.compress(cut, "zstd", asbytes=True), "zstd") if packed else (cut, "none"))
    finished.chunk_count = len(pieces)
    if altered:
        finished.tally_exported.alteration_ids.masters = altered
    return finished, pieces


def collected(job_id: str, *files: tuple[str, bytes], **left: int) -> tuple[pb.JobFinished, Pieces]:
    """A machine's answer to a job about a folder: its files, a piece each, and how many it left."""
    finished = pb.JobFinished(job_id=job_id, attempt=1, outcome=pb.JOB_OUTCOME_SUCCEEDED)
    pieces = Pieces()
    for name, document in files:
        finished.parts.append(
            pb.Part(
                first_chunk=len(pieces),
                chunk_count=1,
                size_bytes=len(document),
                sha256=hashlib.sha256(document).digest(),
                file=pb.FilePart(name=name),
            )
        )
        pieces.append((document, "none"))
    finished.chunk_count = len(pieces)
    finished.files_collected.CopyFrom(pb.FilesCollected(sent=len(files), **left))
    return finished, pieces
