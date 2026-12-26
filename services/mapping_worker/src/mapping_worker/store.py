"""The tenant database side of a mapping, as ``<tenant>_rw``: a dataset's facts, its latest version, a new version.

* ``dataset``: the committed dataset with its profile (ADR-0021, ADR-0052) and its columns' profiles, in file order. A
  dataset whose batch is not committed, or that has no profile yet, has no facts to map. A synced stream's key is
  the one its batch's manifest names (ADR-0155), and so are its foreign keys (ADR-0193).
* ``parents``: the mapping of each stream that a dataset's foreign keys refer to: the live one of its newest dataset,
  else its newest draft. ``unmapped_yet``: those whose first mapping is still to come. ``foreign_keys``: every foreign
  key of the dataset's batch, to see which tables refer to each other.
* ``latest``: the dataset's highest version, whatever its status.
* ``insert``: the version and its audit event in one transaction, as a draft; ``auto_acceptable`` when the mapping
  decided it needs no person (ADR-0062). ``False`` when the dataset got a version in the meantime (any unique rule:
  the version number, the ID, one live version per dataset): the caller returns that one instead.
* ``insert_carried``: a synced stream's later dataset gets a copy of the stream's mapping as its first version, a
  draft ``carried_from`` it (P4-T7a2, ADR-0120), auto-acceptable while auto-acceptance is on.
* ``accept``: an auto-acceptable draft whose dry run passed (the transform worker wrote it) becomes
  ``AUTO_ACCEPTED``, with its audit event; a carried draft only while the version it copies is still live. Anything
  else keeps its status, and a draft that stays one gets a review item in the same transaction (ADR-0063).
* ``unmapped``: the review item of a dataset nothing could be proposed for.
* ``record``: a person's decision (P2-T8b1): the status, who decided and when (also in the document's
  ``provenance``), the version's review item resolved and the audit event, in one transaction. A person accepts a
  draft or an auto-accepted version and rejects a draft. An accepted version replaces the dataset's live one, which
  becomes ``SUPERSEDED`` in the same transaction (P2-T13b2, ADR-0072), and the versions carried from that one are
  carried again from the accepted one (``dcs_transform.carry.follow``, ADR-0120); a live version is otherwise undone
  by restoring an earlier TPS version and replaying (ADR-0068).
* ``save``: a person's edit (P2-T13b2) as a new draft version, after the latest version, with its audit event.
* ``accepted``: a version a person accepted, with its dataset's facts, for Mapping Memory (P2-T8b2).
* ``subject``: what DCS staff may see of a dataset a person asks them about (P2-T13d3, ADR-0078): counts, the
  newest version's number, status, target and confidence, and the open review items' reason codes.

A review item's ID is a UUIDv5 over its kind and subject (the version, or the dataset), so a retried activity finds
the item it opened instead of opening a second. Its payload names the version, entity, reasons and failed checks,
never a value.

The profile's minimum and maximum are values from the file and are not read; its most frequent values are, and
reach a prompt only through the Model Gateway's masking (plan D6, ADR-0055).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import asyncpg

from control_api import semantics
from dcs_cbm.model import Pii
from dcs_contracts.mapping_spec import LIVE
from dcs_transform import carry
from mapping_worker.facts import Column, Dataset, ForeignKey
from mapping_worker.links import Parent
from mapping_worker.spec import Decision

ACTOR = "mapping-worker"
PII_CLASSES = ("none", "pii", "sensitive_pii")
AUDIT_ACTION = "mapping.spec_proposed"
ACCEPTED_ACTION = "mapping.spec_auto_accepted"
REVIEW_ACTION = "review.opened"
DRAFT, AUTO_ACCEPTED, ACCEPTED, REJECTED = "DRAFT", "AUTO_ACCEPTED", "ACCEPTED", "REJECTED"
# A person's decision: the status it gives, the statuses it may start from, and its audit action.
DECISIONS: dict[str, tuple[str, tuple[str, ...], str]] = {
    "accept": (ACCEPTED, (DRAFT, AUTO_ACCEPTED), "mapping.spec_accepted"),
    "reject": (REJECTED, (DRAFT,), "mapping.spec_rejected"),
}
DECIDED, NOT_FOUND, NOT_DECIDABLE = "decided", "not_found", "not_decidable"  # and LIVE_VERSION
SUPERSEDED = "SUPERSEDED"
SUPERSEDED_ACTION = (
    "mapping.spec_superseded"  # details: the dataset, the version and the spec ID that replaced it
)
EDITED_ACTION = "mapping.spec_edited"
SAVED, CONFLICT = "saved", "conflict"  # and NOT_FOUND

# Review items (ADR-0063): their kinds, and why a version waits for a person.
REVIEW_NAMESPACE = uuid.UUID("8ba44c12-616d-4864-88a9-b45db60d925b")  # never changes: IDs are derived from it
SPEC_REVIEW = "mapping_spec"  # subject: the version
UNMAPPED_REVIEW = "dataset_unmapped"  # subject: the dataset
NOT_AUTO_ACCEPTABLE = "not_auto_acceptable"  # below τ_auto, auto-acceptance off, or the LLM budget spent
EDITED = "edited"  # a person's edit: it waits for someone who may accept it (P2-T13b2)
DRY_RUN_FAILED = "dry_run_failed"  # an assertion failed, or the dry run was refused
DRY_RUN_MISSING = "dry_run_missing"  # the dry run did not finish
LIVE_VERSION = "live_version"  # another version of the dataset is live


@dataclass(frozen=True)
class Stored:
    spec_id: str
    version: int
    status: str
    confidence: float
    proposer: str


@dataclass(frozen=True)
class Settled:
    status: str
    dataset_id: str
    version: int
    accepted: bool  # this call accepted it
    review_id: str | None = None  # the review item this call opened


@dataclass(frozen=True)
class Recorded:
    outcome: str  # DECIDED, NOT_FOUND, NOT_DECIDABLE or LIVE_VERSION
    status: str = ""  # the version's status afterwards
    dataset_id: str = ""
    version: int = 0
    changed: bool = False  # this call decided it (False: not decidable, or a retry found its own decision)
    superseded: str = ""  # the live version the accepted one replaced (a retry finds it again)
    batch_id: str = ""  # the dataset's batch


@dataclass(frozen=True)
class Subject:
    rows: int
    columns: int
    version: int = 0  # 0: the dataset has no version
    status: str = ""
    target: str = ""
    confidence: float = 0.0
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class Saved:
    outcome: str  # SAVED, NOT_FOUND or CONFLICT
    spec_id: str = ""
    version: int = 0  # the new version; for CONFLICT, the latest


def review_id(kind: str, subject: uuid.UUID) -> uuid.UUID:
    """The review item of ``kind`` about ``subject``: the same for every attempt."""
    return uuid.uuid5(REVIEW_NAMESPACE, f"{kind}:{subject}")


def review_reasons(
    auto_acceptable: bool, dry_run: Mapping[str, Any] | None, *, live: bool, edited: bool = False
) -> list[str]:
    """Why a draft waits for a person, most decisive first."""
    reasons = [EDITED] if edited else [] if auto_acceptable else [NOT_AUTO_ACCEPTABLE]
    if dry_run is None:
        reasons.append(DRY_RUN_MISSING)
    elif dry_run.get("passed") is not True:
        reasons.append(DRY_RUN_FAILED)
    if live:
        reasons.append(LIVE_VERSION)
    return reasons


def failed_checks(dry_run: Mapping[str, Any] | None) -> list[str]:
    """The names of the dry run's assertions that failed (none when it did not run)."""
    assertions = (dry_run or {}).get("assertions") or []
    return [str(a.get("name")) for a in assertions if isinstance(a, Mapping) and a.get("passed") is not True]


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


async def latest(conn: asyncpg.Connection, dataset_id: uuid.UUID) -> Stored | None:
    row = await conn.fetchrow(
        "SELECT id, version, status, spec ->> 'confidence' AS confidence, proposed_by FROM mapping.mapping_spec "
        "WHERE dataset_id = $1 ORDER BY version DESC LIMIT 1",
        dataset_id,
    )
    if row is None:
        return None
    confidence = float(row["confidence"]) if row["confidence"] is not None else 0.0
    return Stored(str(row["id"]), row["version"], row["status"], confidence, row["proposed_by"])


async def committed(conn: asyncpg.Connection, dataset_id: uuid.UUID) -> bool:
    """Whether the dataset is this tenant's and its batch is committed: a person may edit its mapping."""
    found = await conn.fetchval(
        "SELECT 1 FROM raw_registry.raw_dataset d JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
        "WHERE d.id = $1 AND b.status = 'committed'",
        dataset_id,
    )
    return found is not None


async def document(conn: asyncpg.Connection, dataset_id: uuid.UUID, version: int) -> dict[str, Any] | None:
    """The document of one version of the dataset's mapping."""
    found = _json(
        await conn.fetchval(
            "SELECT spec FROM mapping.mapping_spec WHERE dataset_id = $1 AND version = $2",
            dataset_id,
            version,
        )
    )
    return found if isinstance(found, dict) else None


async def dataset(conn: asyncpg.Connection, dataset_id: uuid.UUID) -> Dataset | None:
    row = await conn.fetchrow(
        "SELECT d.source_id, d.stream, d.name, d.source_locator, d.schema_snapshot ->> 'parser' AS parser, "
        "p.row_count, p.profile, "
        "(SELECT s.entry FROM jsonb_array_elements(b.manifest -> 'streams') AS s(entry) "
        "WHERE s.entry ->> 'stream' = d.stream LIMIT 1) AS entry "
        "FROM raw_registry.raw_dataset d "
        "JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
        "JOIN raw_registry.dataset_profile p ON p.dataset_id = d.id "
        "WHERE d.id = $1 AND b.status = 'committed'",
        dataset_id,
    )
    if row is None:
        return None
    columns = await conn.fetch(
        "SELECT name, original_name, inferred_type, null_count, distinct_count, stats "
        "FROM raw_registry.column_profile WHERE dataset_id = $1 ORDER BY ordinal",
        dataset_id,
    )
    profile, entry = _json(row["profile"]) or {}, _json(row["entry"]) or {}
    scanned = profile.get("scanned_rows")
    return Dataset(
        dataset_id=str(dataset_id),
        name=row["name"],
        source_id=row["source_id"],
        stream=row["stream"],
        row_count=row["row_count"],
        scanned_rows=scanned if isinstance(scanned, int) else row["row_count"],
        columns=(profiled := tuple(profiled_column(c) for c in columns)),
        file=file_name(_json(row["source_locator"]) or {}),
        parser=parser_family(row["parser"]),
        key=declared_key(entry.get("primary_key"), profiled),
        foreign=declared_links(entry.get("foreign_keys"), profiled),
    )


def declared_key(names: Any, columns: Iterable[Column]) -> tuple[str, ...]:
    """The Bronze columns of the key a manifest gives its stream (``primary_key``, in the source's own names); empty
    when it gives none or the dataset lacks one of them."""
    held = {c.original_name or c.name: c.name for c in columns}
    if not isinstance(names, list) or not all(isinstance(n, str) and n in held for n in names):
        return ()
    return tuple(held[n] for n in names)


def declared_links(given: Any, columns: Iterable[Column]) -> tuple[ForeignKey, ...]:
    """The foreign keys a manifest gives its stream (``foreign_keys``), with the dataset's columns as Bronze names
    them; one the dataset lacks a column of is left out."""
    held = tuple(columns)
    found: list[ForeignKey] = []
    for item in given if isinstance(given, list) else []:
        ours, referred = declared_key(item.get("columns"), held), item.get("referred_columns")
        if ours and isinstance(referred, list) and len(referred) == len(ours):
            found.append(ForeignKey(ours, str(item.get("stream")), tuple(str(r) for r in referred)))
    return tuple(found)


async def foreign_keys(conn: asyncpg.Connection, dataset_id: uuid.UUID) -> list[tuple[str, str]]:
    """Each foreign key the dataset's batch declares, as (the stream that has it, the stream it refers to)."""
    rows = await conn.fetch(
        "SELECT DISTINCT s.entry ->> 'stream' AS stream, f.key ->> 'stream' AS parent "
        "FROM raw_registry.raw_dataset d JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id, "
        "jsonb_array_elements(b.manifest -> 'streams') AS s(entry), "
        "jsonb_array_elements(coalesce(s.entry -> 'foreign_keys', '[]'::jsonb)) AS f(key) WHERE d.id = $1",
        dataset_id,
    )
    return [(r["stream"], r["parent"]) for r in rows]


async def unmapped_yet(conn: asyncpg.Connection, source_id: str, streams: Iterable[str]) -> set[str]:
    """Those of a source's ``streams`` that have a profiled dataset and are still to be mapped: no version of any of
    their datasets, and nobody was told that nothing could be proposed."""
    rows = await conn.fetch(
        "SELECT DISTINCT d.stream FROM raw_registry.raw_dataset d "
        "JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
        "JOIN raw_registry.dataset_profile p ON p.dataset_id = d.id "
        "WHERE d.source_id = $1 AND d.stream = ANY($2::text[]) AND b.status = 'committed' "
        "AND NOT EXISTS (SELECT 1 FROM raw_registry.raw_dataset o WHERE o.source_id = d.source_id "
        "AND o.stream = d.stream AND (EXISTS (SELECT 1 FROM mapping.mapping_spec s WHERE s.dataset_id = o.id) "
        "OR EXISTS (SELECT 1 FROM raw_registry.review_item r WHERE r.dataset_id = o.id AND r.kind = $3)))",
        source_id,
        sorted(set(streams)),
        UNMAPPED_REVIEW,
    )
    return {r["stream"] for r in rows}


async def parents(conn: asyncpg.Connection, source_id: str, streams: Iterable[str]) -> dict[str, Parent]:
    """The mapping of each of a source's ``streams``: the live one of its newest dataset that has one, else its newest
    draft, which counts as known while nothing but its dry run stands between it and being accepted."""
    rows = await conn.fetch(
        "SELECT DISTINCT ON (d.stream) d.stream, d.id AS dataset_id, s.spec, s.status = ANY($3::text[]) OR "
        "(s.auto_acceptable AND NOT EXISTS (SELECT 1 FROM raw_registry.review_item r WHERE r.dataset_id = d.id "
        "AND r.kind = $5 AND r.status = 'open' AND r.payload ->> 'spec_id' = s.id::text)) AS known "
        "FROM mapping.mapping_spec s JOIN raw_registry.raw_dataset d ON d.id = s.dataset_id "
        "JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
        "WHERE d.source_id = $1 AND d.stream = ANY($2::text[]) AND b.status = 'committed' "
        "AND s.status = ANY($3::text[] || $4::text) "
        "ORDER BY d.stream, s.status = $4, b.extracted_at DESC, b.id DESC, s.version DESC",
        source_id,
        sorted(set(streams)),
        list(LIVE),
        DRAFT,
        SPEC_REVIEW,
    )
    columns = await conn.fetch(
        "SELECT dataset_id, name, original_name FROM raw_registry.column_profile WHERE dataset_id = ANY($1::uuid[])",
        [r["dataset_id"] for r in rows],
    )
    named: dict[uuid.UUID, dict[str, str]] = {}
    for c in columns:
        named.setdefault(c["dataset_id"], {})[c["original_name"] or c["name"]] = c["name"]
    return {r["stream"]: Parent(_json(r["spec"]), named.get(r["dataset_id"], {}), r["known"]) for r in rows}


def parser_family(parser: str | None) -> str | None:
    """``tally/1`` -> ``tally``: the parser a stream came from (Bronze's ``dcs.parser``), without its version."""
    family = parser.split("/", 1)[0] if parser else ""
    return family or None


def file_name(locator: Mapping[str, Any]) -> str | None:
    """The innermost file a stream came from: the last part of its archive member (``DATA/PARTIES.DBF``, a mail's
    attachment), else the uploaded file. None for a connector's stream."""
    for key in ("archive_member", "file"):
        value = locator.get(key)
        if isinstance(value, str):
            last = value.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip()
            if last:
                return last
    return None


def profiled_column(row: Any) -> Column:
    """A ``raw_registry.column_profile`` row (or a mapping with its columns) as the mapping steps see it."""
    stats = _json(row["stats"]) or {}
    fmt = stats.get("format")
    semantic = (stats.get("semantic") or {}).get("type")
    semantic = semantic if isinstance(semantic, str) else None
    pii = (stats.get("pii") or {}).get("class")
    top = [t.get("value") for t in stats.get("top_values") or [] if isinstance(t, dict)]
    # a profile from before full-2 has no class: its values are withheld as if sensitive
    pii = pii if pii in PII_CLASSES else ("sensitive_pii" if top else "none")
    # the header rules as they are now (ADR-0079 §5): a profile made before a rule was added follows it too
    words = semantics.hint_words(row["original_name"], row["name"])
    said = semantics.from_header(row["inferred_type"], words, semantic)
    if said is not None:
        if semantic in (None, "enum", "free_text"):
            semantic = said[0]
        pii = semantics.stricter(Pii(pii), said[1]).value
    return Column(
        name=row["name"],
        inferred_type=row["inferred_type"],
        null_count=row["null_count"],
        distinct_count=row["distinct_count"] or 0,
        original_name=row["original_name"],
        format=fmt if isinstance(fmt, str) else None,
        ambiguous=stats.get("ambiguous") is True,
        semantic=semantic,
        pii=pii,
        samples=tuple(str(v) for v in top if v is not None),
    )


async def audit(
    conn: asyncpg.Connection,
    action: str,
    target_id: uuid.UUID,
    details: dict[str, Any],
    *,
    target_type: str = "mapping_spec",
    user_id: uuid.UUID | None = None,  # a person's action; else the mapping worker's own
) -> None:
    await conn.execute(
        "INSERT INTO audit_local.event (actor_type, actor_id, action, target_type, target_id, details) "
        "VALUES ($1, $2, $3, $4, $5, $6::jsonb)",
        "system" if user_id is None else "user",
        ACTOR if user_id is None else str(user_id),
        action,
        target_type,
        str(target_id),
        json.dumps(details, ensure_ascii=False),
    )


async def open_review(
    conn: asyncpg.Connection,
    kind: str,
    subject: uuid.UUID,
    dataset_id: uuid.UUID,
    payload: dict[str, Any],
) -> uuid.UUID | None:
    """Open the review item of ``kind`` about ``subject``, with its audit event; its ID, or None when an earlier
    attempt opened it already."""
    ident = review_id(kind, subject)
    async with conn.transaction():
        opened = await conn.fetchval(
            "INSERT INTO raw_registry.review_item (id, dataset_id, kind, payload) VALUES ($1, $2, $3, $4::jsonb) "
            "ON CONFLICT (id) DO NOTHING RETURNING id",
            ident,
            dataset_id,
            kind,
            json.dumps(payload, ensure_ascii=False),
        )
        if opened is None:
            return None
        details = {"kind": kind, "dataset_id": str(dataset_id), "reasons": payload.get("reasons", [])}
        await audit(conn, REVIEW_ACTION, ident, details, target_type="review_item")
    return ident


async def unmapped(conn: asyncpg.Connection, dataset_id: uuid.UUID, reasons: list[str]) -> uuid.UUID | None:
    """The review item of a dataset nothing could be proposed for; ``reasons`` are the mapping's notes."""
    return await open_review(conn, UNMAPPED_REVIEW, dataset_id, dataset_id, {"reasons": reasons})


async def insert(
    conn: asyncpg.Connection, spec_id: uuid.UUID, decision: Decision, *, cbm_version: str
) -> bool:
    doc = {**decision.document, "status": DRAFT}
    acceptable = decision.status == AUTO_ACCEPTED
    details = {
        "dataset_id": doc["dataset_id"],
        "version": doc["version"],
        "status": DRAFT,
        "auto_acceptable": acceptable,
        "confidence": decision.confidence,
        "proposer": decision.proposal.proposer,
        "problems": list(decision.problems),
        "notes": list(decision.notes),
    }
    async with conn.transaction():
        inserted = await conn.fetchval(
            "INSERT INTO mapping.mapping_spec (id, dataset_id, version, status, target_entity, spec, cbm_version, "
            "proposed_by, auto_acceptable) VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9) "
            "ON CONFLICT DO NOTHING RETURNING id",
            spec_id,
            uuid.UUID(doc["dataset_id"]),
            doc["version"],
            DRAFT,
            doc["target_entity"],
            json.dumps(doc, ensure_ascii=False),
            cbm_version,
            decision.proposal.proposer,
            acceptable,
        )
        if inserted is None:
            return False
        await audit(conn, AUDIT_ACTION, spec_id, details)
    return True


async def insert_carried(
    conn: asyncpg.Connection, spec_id: uuid.UUID, root: carry.Root, dataset_id: uuid.UUID, *, acceptable: bool
) -> bool:
    """The dataset's first version, a draft copied from ``root`` (``carried_from`` it), with its audit event; False
    when the dataset got a version in the meantime."""
    doc = carry.document(root.document, dataset_id, 1, DRAFT)
    async with conn.transaction():
        inserted = await conn.fetchval(
            "INSERT INTO mapping.mapping_spec (id, dataset_id, version, status, target_entity, spec, cbm_version, "
            "proposed_by, auto_acceptable, carried_from) VALUES ($1, $2, 1, $3, $4, $5::jsonb, $6, $7, $8, $9) "
            "ON CONFLICT DO NOTHING RETURNING id",
            spec_id,
            dataset_id,
            DRAFT,
            root.target_entity,
            json.dumps(doc, ensure_ascii=False),
            root.cbm_version,
            root.proposed_by,
            acceptable,
            root.spec_id,
        )
        if inserted is None:
            return False
        details = {
            "dataset_id": str(dataset_id),
            "version": 1,
            "status": DRAFT,
            "auto_acceptable": acceptable,
            "carried_from": str(root.spec_id),
        }
        await carry.audit(conn, spec_id, ACTOR, details)
    return True


async def accept(conn: asyncpg.Connection, spec_id: uuid.UUID) -> Settled | None:
    """Accept the version without a person if the mapping found it auto-acceptable and its dry run passed; its
    status afterwards (None: no such version). It stays a draft while another version of its dataset is live. A
    draft that stays one gets its review item, which says why."""
    async with conn.transaction():
        row = await conn.fetchrow(
            "SELECT s.dataset_id, s.version, s.status, s.target_entity, s.auto_acceptable, s.dry_run, s.proposed_by, "
            "s.spec -> 'confidence' AS confidence, s.carried_from, r.status AS root_status "
            "FROM mapping.mapping_spec s LEFT JOIN mapping.mapping_spec r ON r.id = s.carried_from "
            "WHERE s.id = $1 FOR UPDATE OF s",
            spec_id,
        )
        if row is None:
            return None
        dry_run = _json(row["dry_run"])
        settled = Settled(row["status"], str(row["dataset_id"]), row["version"], accepted=False)
        if row["status"] != DRAFT:
            return settled
        live = False
        # a carried draft whose root was replaced meanwhile copies a mapping that no longer holds: a person decides
        acceptable = row["auto_acceptable"] and (
            row["carried_from"] is None or row["root_status"] in (AUTO_ACCEPTED, ACCEPTED)
        )
        if acceptable and (dry_run or {}).get("passed") is True:
            try:
                async with conn.transaction():  # a savepoint: the live-version rule may refuse it
                    await conn.execute(
                        "UPDATE mapping.mapping_spec SET status = $2, decided_at = now(), decided_by = $3, "
                        "spec = jsonb_set(spec, '{status}', to_jsonb($2::text)) WHERE id = $1",
                        spec_id,
                        AUTO_ACCEPTED,
                        ACTOR,
                    )
            except asyncpg.UniqueViolationError:
                live = True
            else:
                await audit(
                    conn,
                    ACCEPTED_ACTION,
                    spec_id,
                    {
                        "dataset_id": settled.dataset_id,
                        "version": settled.version,
                        "dry_run": {"passed": True, "sample_rows": dry_run.get("sample_rows")},
                    },
                )
                await conn.execute(  # an earlier decision's review item, if one is open, has its answer
                    "UPDATE raw_registry.review_item SET status = 'resolved', resolved_at = now() "
                    "WHERE id = $1 AND status = 'open'",
                    review_id(SPEC_REVIEW, spec_id),
                )
                return replace(settled, status=AUTO_ACCEPTED, accepted=True)
        confidence = _json(row["confidence"])
        opened = await open_review(
            conn,
            SPEC_REVIEW,
            spec_id,
            row["dataset_id"],
            {
                "spec_id": str(spec_id),
                "version": settled.version,
                "target_entity": row["target_entity"],
                "confidence": confidence if isinstance(confidence, int | float) else None,
                "reasons": review_reasons(
                    acceptable, dry_run, live=live, edited=row["proposed_by"].startswith("user:")
                ),
                "failed_checks": failed_checks(dry_run),
            },
        )
    return replace(settled, review_id=None if opened is None else str(opened))


async def _replaced(conn: asyncpg.Connection, spec_id: uuid.UUID) -> str:
    """The version that ``spec_id``'s acceptance replaced, from its audit event ("" when none was live)."""
    found = await conn.fetchval(
        "SELECT target_id FROM audit_local.event WHERE action = $1 AND details ->> 'by' = $2 ORDER BY id DESC LIMIT 1",
        SUPERSEDED_ACTION,
        str(spec_id),
    )
    return str(found) if found is not None else ""


async def supersede(
    conn: asyncpg.Connection, dataset_id: uuid.UUID, spec_id: uuid.UUID, user_id: uuid.UUID
) -> str:
    """Retire the dataset's live version, other than ``spec_id``, so that one can be accepted; its spec ID, or ""."""
    live = await conn.fetchrow(
        "SELECT id, version, status FROM mapping.mapping_spec WHERE dataset_id = $1 AND id <> $2 "
        "AND status IN ('AUTO_ACCEPTED', 'ACCEPTED') FOR UPDATE",
        dataset_id,
        spec_id,
    )
    if live is None:
        return ""
    await conn.execute(
        "UPDATE mapping.mapping_spec SET status = $2, spec = jsonb_set(spec, '{status}', to_jsonb($2::text)) "
        "WHERE id = $1",
        live["id"],
        SUPERSEDED,
    )
    details = {
        "dataset_id": str(dataset_id),
        "version": live["version"],
        "from": live["status"],
        "by": str(spec_id),
    }
    await audit(conn, SUPERSEDED_ACTION, live["id"], details, user_id=user_id)
    return str(live["id"])


async def record(conn: asyncpg.Connection, spec_id: uuid.UUID, decision: str, user_id: uuid.UUID) -> Recorded:
    """A person's decision about the version (``accept`` or ``reject``). An accepted version replaces the dataset's
    live one. A retry that finds the same person's same decision changes nothing and reports it decided, with the
    version it replaced."""
    status, starts, action = DECISIONS[decision]
    actor = f"user:{user_id}"
    async with conn.transaction():
        row = await conn.fetchrow(
            "SELECT m.dataset_id, m.version, m.status, m.decided_by, d.batch_id FROM mapping.mapping_spec m "
            "JOIN raw_registry.raw_dataset d ON d.id = m.dataset_id WHERE m.id = $1 FOR UPDATE OF m",
            spec_id,
        )
        if row is None:
            return Recorded(NOT_FOUND)
        found = Recorded(
            NOT_DECIDABLE,
            row["status"],
            str(row["dataset_id"]),
            row["version"],
            batch_id=str(row["batch_id"]),
        )
        if row["status"] == status and row["decided_by"] == actor:
            replaced = await _replaced(conn, spec_id) if status == ACCEPTED else ""
            return replace(found, outcome=DECIDED, superseded=replaced)
        if row["status"] not in starts:
            return found
        superseded = await supersede(conn, row["dataset_id"], spec_id, user_id) if status == ACCEPTED else ""
        try:
            async with conn.transaction():  # a savepoint: the live-version rule may refuse it
                await conn.execute(
                    "UPDATE mapping.mapping_spec SET status = $2, decided_at = now(), decided_by = $3, "
                    "spec = jsonb_set(jsonb_set(spec, '{status}', to_jsonb($2::text)), '{provenance}', "
                    "(spec -> 'provenance') || jsonb_build_object('reviewed_by', $3::text, 'reviewed_at', "
                    "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'))) WHERE id = $1",
                    spec_id,
                    status,
                    actor,
                )
        except asyncpg.UniqueViolationError:
            return replace(found, outcome=LIVE_VERSION)
        if superseded:  # the stream's later datasets carried the replaced version: they carry this one now
            await carry.follow(conn, uuid.UUID(superseded), spec_id, actor=actor, now=datetime.now(UTC))
        await conn.execute(
            "UPDATE raw_registry.review_item SET status = 'resolved', resolved_at = now(), resolved_by = $2 "
            "WHERE id = $1 AND status = 'open'",
            review_id(SPEC_REVIEW, spec_id),
            user_id,
        )
        await audit(
            conn,
            action,
            spec_id,
            {"dataset_id": found.dataset_id, "version": found.version, "from": row["status"]},
            user_id=user_id,
        )
    return replace(found, outcome=DECIDED, status=status, changed=True, superseded=superseded)


async def save(
    conn: asyncpg.Connection,
    spec_id: uuid.UUID,
    dataset_id: uuid.UUID,
    base_version: int,
    doc: Mapping[str, Any],
    user_id: uuid.UUID,
    *,
    cbm_version: str,
) -> Saved:
    """A person's edit as the dataset's next version, a draft, when ``base_version`` is still its latest; with its
    audit event. A retry that finds ``spec_id`` stored reports it saved."""
    async with conn.transaction():
        own = await conn.fetchval("SELECT version FROM mapping.mapping_spec WHERE id = $1", spec_id)
        if own is not None:
            return Saved(SAVED, str(spec_id), own)
        latest = await conn.fetchval(
            "SELECT max(version) FROM mapping.mapping_spec WHERE dataset_id = $1", dataset_id
        )
        if (latest or 0) != base_version:
            return Saved(CONFLICT, version=latest or 0)
        version = base_version + 1
        proposer = f"user:{user_id}"
        stored = {
            **doc,
            "dataset_id": str(dataset_id),
            "version": version,
            "status": DRAFT,
            "provenance": {"proposer": proposer},
        }
        inserted = await conn.fetchval(
            "INSERT INTO mapping.mapping_spec (id, dataset_id, version, status, target_entity, spec, cbm_version, "
            "proposed_by, auto_acceptable) VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, false) "
            "ON CONFLICT DO NOTHING RETURNING id",
            spec_id,
            dataset_id,
            version,
            DRAFT,
            stored["target_entity"],
            json.dumps(stored, ensure_ascii=False),
            cbm_version,
            proposer,
        )
        if inserted is None:  # another edit took the version number first
            latest = await conn.fetchval(
                "SELECT max(version) FROM mapping.mapping_spec WHERE dataset_id = $1", dataset_id
            )
            return Saved(CONFLICT, version=latest or 0)
        details = {
            "dataset_id": str(dataset_id),
            "version": version,
            "status": DRAFT,
            "base_version": base_version,
        }
        await audit(conn, EDITED_ACTION, spec_id, details, user_id=user_id)
    return Saved(SAVED, str(spec_id), version)


async def accepted(conn: asyncpg.Connection, spec_id: uuid.UUID) -> tuple[dict[str, Any], Dataset] | None:
    """The document of a version a person accepted and its dataset's facts; None for a version in any other status.
    ``ACCEPTED`` is only ever a person's decision (``record``): an auto-accepted version is ``AUTO_ACCEPTED``."""
    row = await conn.fetchrow(
        "SELECT dataset_id, spec FROM mapping.mapping_spec WHERE id = $1 AND status = $2", spec_id, ACCEPTED
    )
    if row is None:
        return None
    facts = await dataset(conn, row["dataset_id"])
    document = _json(row["spec"])
    if facts is None or not isinstance(document, dict):
        return None
    return document, facts


# The reason codes a review item may give (``review_reasons``); an unmapped dataset's item gives the mapping's notes,
# which may name columns, so it is reported by its kind alone.
REASON_CODES = (EDITED, NOT_AUTO_ACCEPTABLE, DRY_RUN_FAILED, DRY_RUN_MISSING, LIVE_VERSION)


async def subject(conn: asyncpg.Connection, dataset_id: uuid.UUID) -> Subject | None:
    """What DCS staff may see of a committed dataset of this tenant; None when there is none. Never its name, a
    header or a value."""
    rows = await conn.fetchval(
        "SELECT d.row_count FROM raw_registry.raw_dataset d JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
        "WHERE d.id = $1 AND b.status = 'committed'",
        dataset_id,
    )
    if rows is None:
        return None
    columns = await conn.fetchval(
        "SELECT count(*) FROM raw_registry.column_profile WHERE dataset_id = $1", dataset_id
    )
    items = await conn.fetch(
        "SELECT kind, payload FROM raw_registry.review_item WHERE dataset_id = $1 AND status = 'open' "
        "ORDER BY created_at DESC",
        dataset_id,
    )
    reasons: list[str] = []
    for item in items:
        given = (
            [UNMAPPED_REVIEW]
            if item["kind"] == UNMAPPED_REVIEW
            else (_json(item["payload"]) or {}).get("reasons")
        )
        for reason in given if isinstance(given, list) else []:
            if reason in (UNMAPPED_REVIEW, *REASON_CODES) and reason not in reasons:
                reasons.append(reason)
    found = Subject(rows=rows, columns=columns, reasons=tuple(reasons))
    newest = await conn.fetchrow(
        "SELECT version, status, target_entity AS target, spec ->> 'confidence' AS confidence "
        "FROM mapping.mapping_spec WHERE dataset_id = $1 ORDER BY version DESC LIMIT 1",
        dataset_id,
    )
    if newest is None:
        return found
    confidence = float(newest["confidence"]) if newest["confidence"] is not None else 0.0
    return replace(
        found,
        version=newest["version"],
        status=newest["status"],
        target=newest["target"] or "",
        confidence=confidence,
    )
