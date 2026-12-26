"""``mapping.map_dataset`` (P2-T6a2, ADR-0050): a profiled dataset becomes a Mapping Spec version.

1. **The tenant DB**, as ``<tenant>_rw`` (``TenantRw``, ADR-0047). A dataset that already has a version gets that
   version back: nothing is proposed again (re-mapping is the Workbench's, P2-T13b). Otherwise its facts: the
   committed dataset, its profile and its columns' profiles. A dataset without them is refused.
2. **The organisation's locale**: its country and the books' currency (business profile), from the Control DB.
   A later dataset of an API stream, a database table or a paired machine's whose earlier one has a live mapping
   (``dcs_transform.carry.root``) gets a copy of it, carried from it, when it has the columns the mapping needs
   (``carry.needs``; P4-T7a2, ADR-0120; ADR-0155): no template, rules or model, and it is auto-acceptable while
   ``fuel_lines.auto_accept`` is on. One that lacks some, or whose rows the source now tells apart by other columns,
   is mapped afresh below and waits for a person whatever its confidence, with a note saying which. A stream a
   read of a Tally company only brings along (``dcs_cbm.templates.kept``, ADR-0163) is ``KEPT`` in Bronze: no
   version, no model, no review item. So is what a printed report leaves beside its rows (``PRINTED_ASIDE``,
   ADR-0168 §7): page heads and totals, which every report has.
3. **Rules first** (ADR-0049): ``classify`` and the rule draft. The worker's ``EntityIndex`` (ADR-0060) tells the
   classifier how close the dataset's name and headers are to each entity, and its ``Calibration`` (ADR-0061) what
   the classifier's confidence has meant on the corpus. Mapping Memory (P2-T8c, ADR-0063 §5) says which fields people
   accepted before for columns with nearly the same headers, the organisation's own and, when enough of them agree,
   other organisations' (``fuel_lines.mapping_memory``, ``fuel_lines.mapping_memory_shared_orgs``). When no column
   names a field of any entity, no version is stored, the dataset gets a review item (ADR-0063) and the result is
   ``UNMAPPED``.
4. **The model**, through the Model Gateway, unless LLM processing is off for the organisation or the platform.
   The prompt shows the columns' most frequent values (``fuel_lines.prompt_sample_values``), which the gateway masks
   with a key derived from the tenant's own (``Vault.derive``, ADR-0055). Its answer is reconciled with the rule
   draft: the target's confidence is the calibration's for the model choosing the same entity or another. When the
   model cannot be used the rule draft goes on alone, with a note saying why: no route in the
   organisation's region, a prompt the scanner stopped, a refusal, an answer that does not fit, a provider that
   refused the request. When the organisation's monthly LLM budget is spent the rule draft goes to review, whatever
   its confidence (ADR-0056). While the provider is unavailable the activity fails and is retried; its last attempt
   (``MAP_ATTEMPTS``) uses the rule draft.
5. **The decision**: ``spec.choose`` compiles the proposal and compares its confidence with τ_auto
   (``fuel_lines.auto_accept`` and ``fuel_lines.auto_accept_percent``).
6. **The version** is stored as a draft with the ID the workflow made, with its audit event, in one transaction;
   ``auto_acceptable`` keeps the decision (ADR-0062). Then ``mapping.spec_proposed`` goes to the organisation's live
   channel.

``mapping.decide_version`` runs after the version's dry run (queue ``dry-run``, the transform worker), whether
it passed, failed or did not finish: an auto-acceptable draft whose dry run passed becomes ``AUTO_ACCEPTED``
(``store.accept``) and the tenant's TPS gets its new version in the same transaction (``dcs_transform.tps.record``,
ADR-0068), and ``mapping.spec_auto_accepted`` goes to the live channel. Any other draft gets a review item
that says why (ADR-0063), and ``review.opened`` goes to the live channel.

``mapping.record_decision`` records a person's decision (P2-T8b1), which control-api asked for and waits on:
``store.record`` (an accepted version records the TPS in the same transaction), then ``mapping.spec_decided`` to
the live channel. A version that is not in this tenant's
database is ``not_found``, whatever organisation it belongs to. An accepted version replaces the dataset's live one
(P2-T13b2, ADR-0072).

``mapping.save_edit`` stores a person's edit from the Mapping Workbench (P2-T13b2, ADR-0072): ``edits.edited`` makes
the document, ``dcs_transform.prepare_document`` compiles it for its dataset exactly as a load will, and
``store.save`` keeps it as the dataset's next version, a draft, when the person edited the latest one. Then
``mapping.spec_proposed`` goes to the live channel.

``mapping.help_subject`` answers control-api when a person asks the DCS team about a dataset (P2-T13d3,
ADR-0078): ``not_found`` unless the dataset is this tenant's and committed, else ``store.subject``'s counts, CBM
names and reason codes, which go into the concierge case staff see.

``mapping.remember`` keeps an accepted version's single-column fields in Mapping Memory (P2-T8b2, ``memory``): the
columns' metadata and embeddings, in the Control DB under the organisation (``control_api.memory``), unless
``fuel_lines.mapping_memory`` is off. Only a version a person accepted is remembered.

Messages and notes name entities, fields, columns and settings, never cell values.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

import asyncpg
from sqlalchemy import select
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api.db import Database
from control_api.llm import ModelRoute, RouteError
from control_api.memory import Recalled, Remembered
from control_api.models import Org
from control_api.realtime import Publisher, org_channel
from control_api.settings import ControlSettings
from control_api.tenant_rw import CredentialError, TenantRw
from dcs_cbm import CBM_VERSION
from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef
from dcs_cbm.templates import kept
from dcs_common import context
from dcs_common.tenant import TenantContext
from dcs_contracts.llm import LlmMode
from dcs_contracts.workflows import (
    DECIDE_VERSION_ACTIVITY,
    HELP_SUBJECT_ACTIVITY,
    MAP_DATASET_ACTIVITY,
    MAPPING_REFUSED,
    NORMALISE_TOOL_ACTIVITY,
    RECORD_DECISION_ACTIVITY,
    REMEMBER_ACTIVITY,
    SAVE_EDIT_ACTIVITY,
    DecideInput,
    DecisionInput,
    DecisionResult,
    EditInput,
    EditResult,
    HelpInput,
    HelpSubject,
    MapDatasetInput,
    MappingResult,
    NormaliseInput,
    NormaliseResult,
)
from dcs_model_gateway import (
    Ask,
    BudgetSpentError,
    InvalidAnswerError,
    LlmNotAllowedError,
    ModelGateway,
    ModelRefusedError,
    Price,
    PromptLeakError,
    ProviderFailedError,
    ProviderUnavailableError,
    Route,
)
from dcs_transform import TransformError, carry, prepare_document, tps
from dcs_transform.loader import field_dictionary
from dcs_vault import Vault
from mapping_worker import links, memory, normalise, relink, store, templated, wide
from mapping_worker.calibration import Calibration
from mapping_worker.classify import Classification, Recalls, classify
from mapping_worker.edits import edited
from mapping_worker.facts import Dataset, Locale
from mapping_worker.prompting import MODEL_ONLY, TASK, inputs, reconcile, samples
from mapping_worker.proposal import Proposal
from mapping_worker.rules import draft
from mapping_worker.similarity import EntityIndex
from mapping_worker.spec import Decision, choose, decide
from mapping_worker.workflows import MAP_ATTEMPTS

log = logging.getLogger(__name__)

AUTO_ACCEPT = "fuel_lines.auto_accept"
AUTO_ACCEPT_PERCENT = "fuel_lines.auto_accept_percent"
SAMPLE_VALUES = "fuel_lines.prompt_sample_values"
MAPPING_MEMORY = "fuel_lines.mapping_memory"
MAPPING_MEMORY_SHARED = "fuel_lines.mapping_memory_shared_orgs"
MASK_PURPOSE = "prompt-masking"
PROPOSED_EVENT = "mapping.spec_proposed"
ACCEPTED_EVENT = "mapping.spec_auto_accepted"
UNMAPPED_EVENT = "mapping.dataset_unmapped"
REVIEW_EVENT = "review.opened"
DECIDED_EVENT = "mapping.spec_decided"
MODEL_UNAVAILABLE = "ModelUnavailable"
FIRST_VERSION = 1
NO_TARGET = "no column names a field of any CBM entity"
KEPT = "kept in Bronze as it came: no template needs it"
PRINTED_ASIDE = ("printed", "quarantined rows")  # a parser and its dataset for lines that are no rows
ASIDE = "kept in Bronze as it came: page heads, totals and other lines of a printed report that are no rows"
NO_VALID_SPEC = "neither the model's answer nor the rule draft is a valid Mapping Spec"
WAITING = "WAITING"  # a table it refers to is still to be mapped: the workflow asks again
CARRIED = "carried from the stream's mapping {spec_id} (version {version} of dataset {dataset_id})"
CANNOT_CARRY = "the stream's mapping needs columns this dataset lacks ({columns}): it waits for a person"
REKEYED = (
    "the source tells the stream's rows apart by other columns than before: its mapping waits for a person"
)


@dataclass(frozen=True)
class Asked:
    """What asking the model gave: its proposal (None when it was not asked or not used), the notes saying why, and
    whether the version must wait for review whatever its confidence (the budget is spent)."""

    proposal: Proposal | None
    notes: list[str]
    review: bool = False


def refused(message: str) -> ApplicationError:
    return ApplicationError(message, type=MAPPING_REFUSED, non_retryable=True)


class Settings(Protocol):
    async def get_bool(self, key: str) -> bool: ...

    async def get_int(self, key: str) -> int: ...


class Ledger(Protocol):
    """What the activity asks the Control DB about the model (``control_api.llm.LlmLedger``)."""

    async def llm_mode(self, org_id: uuid.UUID) -> LlmMode: ...

    async def route(self, org_id: uuid.UUID) -> ModelRoute: ...


class OrgFacts(Protocol):
    async def locale(self, org_id: uuid.UUID) -> Locale | None: ...


class Memory(Protocol):
    """Where accepted fields are kept (``control_api.memory.MappingMemory``)."""

    async def remember(
        self, org_id: uuid.UUID, spec_id: uuid.UUID, rows: Sequence[Remembered], *, model: str
    ) -> int: ...

    async def recall(
        self,
        org_id: uuid.UUID,
        vectors: Sequence[Sequence[float]],
        *,
        model: str,
        min_similarity: float,
        shared_orgs: int,
    ) -> list[list[Recalled]]: ...


@dataclass
class ControlFacts:
    """The organisation's locale from the Control DB (``org``: country, business profile), in its own scope."""

    db: Database

    async def locale(self, org_id: uuid.UUID) -> Locale | None:
        async with self.db.org_tx(org_id, None) as s:
            row = (
                await s.execute(select(Org.country, Org.business_profile).where(Org.id == org_id))
            ).one_or_none()
        if row is None:
            return None
        currency = (row.business_profile or {}).get("currency")
        return Locale(row.country, currency if isinstance(currency, str) and currency else None)


def cbm_entities() -> dict[str, EntityDef]:
    """The CBM this code was built with, by table."""
    return {e.table: e for e in CBM.entities}


def _uuid(value: str, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise refused(f"the {what} ID is not a UUID") from None


def _stored(dataset_id: str, found: store.Stored, *, created: bool) -> MappingResult:
    return MappingResult(
        dataset_id, found.status, found.spec_id, found.version, found.confidence, found.proposer, created
    )


@dataclass
class MappingActivities:
    settings: ControlSettings
    db: Database  # the Control DB as dcs_control_mapping
    vault: Vault
    config: Settings
    ledger: Ledger
    gateway: ModelGateway
    org: OrgFacts
    publisher: Publisher | None = None
    entities: Mapping[str, EntityDef] = field(default_factory=cbm_entities)
    dictionary: Mapping[str, Any] = field(default_factory=field_dictionary)
    index: EntityIndex | None = None  # the worker always has one; None: the rules alone
    calibration: Calibration | None = None  # the worker always has one; None: the raw confidence
    memory: Memory | None = None  # the worker always has one; None: nothing is remembered
    record_tps: Callable[..., Awaitable[tps.Recorded]] = (
        tps.record
    )  # the live mappings' TPS version (ADR-0068)

    def all(self) -> list[Any]:
        return [
            self.map_dataset,
            self.decide_version,
            self.record_decision,
            self.save_edit,
            self.help_subject,
            self.remember,
            self.normalise_tool,
        ]

    @contextlib.asynccontextmanager
    async def tenant_db(self, ctx: TenantContext) -> AsyncIterator[asyncpg.Connection]:
        """A connection to the tenant DB as ``<tenant>_rw``, after the TenantContext guard (``TenantRw``)."""
        try:
            async with TenantRw(self.settings, self.db, self.vault).connect(ctx) as conn:
                yield conn
        except CredentialError as exc:
            raise refused(str(exc)) from None

    async def mask_key(self, ctx: TenantContext) -> bytes:
        """The key that masks this tenant's values in prompts, derived from its own key."""
        try:
            tkey = await TenantRw(self.settings, self.db, self.vault).tenant_key(ctx)
        except CredentialError as exc:
            raise refused(str(exc)) from None
        return await self.vault.derive(tkey, MASK_PURPOSE)

    async def threshold(self) -> float:
        """τ_auto: the confidence a version needs to be accepted without a person; above any when it is off."""
        if not await self.config.get_bool(AUTO_ACCEPT):
            return math.inf
        return await self.config.get_int(AUTO_ACCEPT_PERCENT) / 100

    @activity.defn(name=MAP_DATASET_ACTIVITY)
    async def map_dataset(self, inp: MapDatasetInput) -> MappingResult:
        ctx = TenantContext(_uuid(inp.org_id, "organisation"), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        dataset_id, spec_id = _uuid(inp.dataset_id, "dataset"), _uuid(inp.spec_id, "spec")
        async with self.tenant_db(ctx) as conn:
            found = await store.latest(conn, dataset_id)
            data = await store.dataset(conn, dataset_id) if found is None else None
            root = await carry.root(conn, dataset_id) if data is not None else None
        if found is not None:  # this run's own version (an earlier attempt stored it) or an earlier run's
            return _stored(inp.dataset_id, found, created=found.spec_id == str(spec_id))
        if data is None:
            raise refused("the dataset is not committed and profiled")
        review: str | None = None  # why the version waits for a person whatever its confidence
        if (
            root is not None
        ):  # a synced stream's later dataset: its stream's mapping, if it can load it (ADR-0120, ADR-0155)
            missing = sorted(carry.needs(root.document, self.entities) - set(data.source_columns))
            if not missing and not root.rekeyed:
                return await self._carried(ctx, data, spec_id, root)
            review = CANNOT_CARRY.format(columns=", ".join(missing)) if missing else REKEYED
        data, unlinked = await self._linked(ctx, data, wait=inp.wait)
        if unlinked is None:
            return MappingResult(inp.dataset_id, WAITING)
        locale = await self.org.locale(ctx.org_id)
        if locale is None:
            raise refused("no such organisation")

        decision = await self._templated(
            ctx, data, locale, review=review is not None
        )  # a known export: no classifier, no model (P2-T10)
        if decision is None and review is None and kept(data.parser, data.name, keyed=data.key_held):
            log.info("dataset kept as it came", extra={"dataset_id": data.dataset_id})
            return MappingResult(data.dataset_id, "KEPT", notes=[KEPT])
        if decision is None and (data.parser, data.name) == PRINTED_ASIDE:
            log.info("dataset kept as it came", extra={"dataset_id": data.dataset_id})
            return MappingResult(data.dataset_id, "KEPT", notes=[ASIDE])
        if decision is None:
            data = wide.unpivoted(data) or data  # a column per month: read as a row per month (P2-T6b2)
            decision, notes = await self._proposed(ctx, data, locale, review=review is not None)
            if decision is None:
                return await self._unmapped(ctx, data, [*notes, *unlinked, *([review] if review else [])])
        if said := (*unlinked, *([review] if review else [])):
            decision = replace(
                decision, proposal=replace(decision.proposal, notes=(*decision.proposal.notes, *said))
            )

        async with self.tenant_db(ctx) as conn:
            created = await store.insert(conn, spec_id, decision, cbm_version=CBM_VERSION)
            found = None if created else await store.latest(conn, dataset_id)
        if found is not None:  # another writer got there first
            return _stored(inp.dataset_id, found, created=False)
        if not created:  # pragma: no cover - a conflict always leaves a version to read
            raise ApplicationError("the version was neither stored nor found")
        acceptable = decision.status == store.AUTO_ACCEPTED
        result = MappingResult(
            inp.dataset_id,
            store.DRAFT,
            str(spec_id),
            FIRST_VERSION,
            decision.confidence,
            decision.proposal.proposer,
            True,
            list(decision.problems),
            list(decision.notes),
        )
        log.info(
            "mapping spec proposed",
            extra={
                "dataset_id": result.dataset_id,
                "spec_id": result.spec_id,
                "auto_acceptable": acceptable,
                "confidence": result.confidence,
                "proposer": result.proposer,
            },
        )
        await self._publish(
            ctx,
            {
                "type": PROPOSED_EVENT,
                "dataset_id": result.dataset_id,
                "spec_id": result.spec_id,
                "version": result.version,
                "status": result.status,
                "auto_acceptable": acceptable,
                "confidence": result.confidence,
                "target_entity": decision.document["target_entity"],
            },
        )
        return result

    async def _linked(
        self, ctx: TenantContext, data: Dataset, *, wait: bool
    ) -> tuple[Dataset, tuple[str, ...] | None]:
        """The dataset with its foreign keys as links to the tables they refer to (``links``), and a note for each
        that is none; None for the notes when ``wait`` and such a table is still to be mapped."""
        if not data.foreign:
            return data, ()
        streams = {key.stream for key in data.foreign}
        async with self.tenant_db(ctx) as conn:
            if wait:
                keys = await store.foreign_keys(conn, uuid.UUID(data.dataset_id))
                if await store.unmapped_yet(conn, data.source_id, links.awaited(data.stream, keys)):
                    return data, None
            parents = await store.parents(conn, data.source_id, streams)
        found, notes = links.resolved(data, parents, self.entities)
        return replace(data, links=found), notes

    async def _carried(
        self, ctx: TenantContext, data: Dataset, spec_id: uuid.UUID, root: carry.Root
    ) -> MappingResult:
        """The dataset's first version, a draft copied from its stream's mapping (``store.insert_carried``)."""
        dataset_id = uuid.UUID(data.dataset_id)
        acceptable = await self.config.get_bool(AUTO_ACCEPT)
        async with self.tenant_db(ctx) as conn:
            created = await store.insert_carried(conn, spec_id, root, dataset_id, acceptable=acceptable)
            found = None if created else await store.latest(conn, dataset_id)
        if found is not None:  # another writer got there first
            return _stored(data.dataset_id, found, created=False)
        if not created:  # pragma: no cover - a conflict always leaves a version to read
            raise ApplicationError("the version was neither stored nor found")
        confidence = root.document.get("confidence")
        note = CARRIED.format(
            spec_id=root.spec_id, version=root.document.get("version"), dataset_id=root.dataset_id
        )
        result = MappingResult(
            data.dataset_id,
            store.DRAFT,
            str(spec_id),
            FIRST_VERSION,
            float(confidence) if isinstance(confidence, int | float) else 0.0,
            root.proposed_by,
            True,
            [],
            [note],
        )
        log.info(
            "mapping spec carried",
            extra={
                "dataset_id": result.dataset_id,
                "spec_id": result.spec_id,
                "carried_from": str(root.spec_id),
            },
        )
        await self._publish(
            ctx,
            {
                "type": PROPOSED_EVENT,
                "dataset_id": result.dataset_id,
                "spec_id": result.spec_id,
                "version": result.version,
                "status": result.status,
                "auto_acceptable": acceptable,
                "confidence": result.confidence,
                "target_entity": root.target_entity,
            },
        )
        return result

    async def _templated(
        self, ctx: TenantContext, data: Dataset, locale: Locale, *, review: bool = False
    ) -> Decision | None:
        """The version a mapping template writes (ADR-0067); None when no template knows the dataset, or the one
        that does writes no valid spec from its columns. ``review``: it waits for a person, whatever its
        confidence."""
        proposal = links.applied(templated.propose(data, self.entities, locale), data, self.entities)
        if proposal is None:
            return None
        return decide(
            proposal,
            data,
            version=FIRST_VERSION,
            threshold=math.inf if review else await self.threshold(),
            tenant_id=ctx.tenant_id,
            entities=self.entities,
            dictionary=self.dictionary,
        )

    async def _proposed(
        self, ctx: TenantContext, data: Dataset, locale: Locale, *, review: bool = False
    ) -> tuple[Decision | None, list[str]]:
        """The rules' and the model's version, or None with the notes that say why there is none. ``review``: it
        waits for a person, whatever its confidence."""
        similarity = await asyncio.to_thread(self.index.similarities, data) if self.index else None
        recalled = await self._recall(ctx, data)
        classification = classify(data, self.entities, similarity, self.calibration, recalled)
        rules = draft(classification, data, self.entities, locale)
        if rules is None:
            return None, [NO_TARGET]
        asked = await self._ask(ctx, data, classification, locale, rules)
        rules = replace(rules, notes=(*rules.notes, *asked.notes))
        decision = choose(
            asked.proposal,
            rules,
            data,
            version=FIRST_VERSION,
            threshold=math.inf if asked.review or review else await self.threshold(),
            tenant_id=ctx.tenant_id,
            entities=self.entities,
            dictionary=self.dictionary,
            zone=locale.time_zone,
        )
        return decision, [] if decision is not None else [*rules.notes, NO_VALID_SPEC]

    @activity.defn(name=DECIDE_VERSION_ACTIVITY)
    async def decide_version(self, inp: DecideInput) -> str:
        """The version's status after its dry run: accepted without a person when it may be (``store.accept``),
        else a draft with a review item."""
        ctx = TenantContext(_uuid(inp.org_id, "organisation"), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        async with self.tenant_db(ctx) as conn, conn.transaction():
            settled = await store.accept(conn, _uuid(inp.spec_id, "spec"))
            if (
                settled is not None and settled.accepted
            ):  # the pipeline changed: its version, in this transaction
                await self.record_tps(
                    conn, reason=f"mapping spec {inp.spec_id} auto-accepted", actor=store.ACTOR
                )
        if settled is None:
            raise refused("no such mapping spec")
        if settled.accepted:
            log.info(
                "mapping spec auto-accepted", extra={"dataset_id": settled.dataset_id, "spec_id": inp.spec_id}
            )
            await self._publish(
                ctx,
                {
                    "type": ACCEPTED_EVENT,
                    "dataset_id": settled.dataset_id,
                    "spec_id": inp.spec_id,
                    "version": settled.version,
                    "status": settled.status,
                },
            )
        if settled.review_id is not None:
            log.info(
                "mapping spec waits for review",
                extra={"dataset_id": settled.dataset_id, "spec_id": inp.spec_id},
            )
            await self._publish(
                ctx,
                {
                    "type": REVIEW_EVENT,
                    "review_id": settled.review_id,
                    "kind": store.SPEC_REVIEW,
                    "dataset_id": settled.dataset_id,
                    "spec_id": inp.spec_id,
                },
            )
        return settled.status

    @activity.defn(name=RECORD_DECISION_ACTIVITY)
    async def record_decision(self, inp: DecisionInput) -> DecisionResult:
        """A person accepts or rejects a version (``store.record``). The references of the tables that refer to an
        accepted one follow it (``relink``)."""
        ctx = TenantContext(_uuid(inp.org_id, "organisation"), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        if inp.decision not in store.DECISIONS:
            raise refused("the decision must be accept or reject")
        spec_id, user_id = _uuid(inp.spec_id, "spec"), _uuid(inp.user_id, "user")
        async with self.tenant_db(ctx) as conn, conn.transaction():
            done = await store.record(conn, spec_id, inp.decision, user_id)
            followed = relink.Followed()
            if done.outcome == store.DECIDED and done.status == store.ACCEPTED and not done.changed:
                followed = await relink.before(conn, spec_id)
            elif done.changed and done.status == store.ACCEPTED:
                followed = await relink.relink(
                    conn,
                    spec_id,
                    done.superseded,
                    self.entities,
                    self.dictionary,
                    tenant_id=ctx.tenant_id,
                    user_id=user_id,
                )
                await self.record_tps(
                    conn, reason=f"mapping spec {inp.spec_id} accepted", actor=f"user:{user_id}"
                )
        if done.changed:
            log.info(
                "mapping spec decided",
                extra={"dataset_id": done.dataset_id, "spec_id": inp.spec_id, "status": done.status},
            )
            await self._publish(
                ctx,
                {
                    "type": DECIDED_EVENT,
                    "dataset_id": done.dataset_id,
                    "spec_id": inp.spec_id,
                    "version": done.version,
                    "status": done.status,
                },
            )
        for w in followed.written:
            log.info("mapping spec relinked", extra={"dataset_id": w.dataset_id, "spec_id": w.spec_id})
            await self._publish(
                ctx,
                {
                    "type": ACCEPTED_EVENT,
                    "dataset_id": w.dataset_id,
                    "spec_id": w.spec_id,
                    "version": w.version,
                    "status": store.AUTO_ACCEPTED,
                },
            )
        return DecisionResult(
            inp.spec_id,
            done.outcome,
            done.status,
            done.dataset_id,
            done.version,
            done.superseded,
            done.batch_id,
            followed.batch_id,
        )

    @activity.defn(name=SAVE_EDIT_ACTIVITY)
    async def save_edit(self, inp: EditInput) -> EditResult:
        """A person's edit as the dataset's next version, a draft, when it compiles for the dataset."""
        ctx = TenantContext(_uuid(inp.org_id, "organisation"), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        dataset_id, spec_id = _uuid(inp.dataset_id, "dataset"), _uuid(inp.spec_id, "spec")
        user_id = _uuid(inp.user_id, "user")
        if inp.base_version < 0:
            raise refused("the base version cannot be negative")
        async with self.tenant_db(ctx) as conn:
            if not await store.committed(conn, dataset_id):
                return EditResult(store.NOT_FOUND)
            latest = await store.latest(conn, dataset_id)
            if (latest.version if latest is not None else 0) != inp.base_version and (
                latest is None
                or latest.spec_id != str(spec_id)  # not this edit, stored by an earlier attempt
            ):
                return EditResult(store.CONFLICT, version=latest.version if latest is not None else 0)
            base = await store.document(conn, dataset_id, inp.base_version) if inp.base_version else None
            doc = edited(inp.spec, base, dataset_id=dataset_id, version=inp.base_version + 1, user_id=user_id)
            try:
                await prepare_document(
                    conn,
                    ctx.tenant_id,
                    dataset_id,
                    doc,
                    entities=self.entities,
                    dictionary=self.dictionary,
                    trial=True,
                )
            except TransformError as exc:
                return EditResult("invalid", problems=exc.problems)
            saved = await store.save(
                conn, spec_id, dataset_id, inp.base_version, doc, user_id, cbm_version=CBM_VERSION
            )
        if saved.outcome != store.SAVED:
            return EditResult(saved.outcome, version=saved.version)
        log.info("mapping spec edited", extra={"dataset_id": inp.dataset_id, "spec_id": saved.spec_id})
        await self._publish(
            ctx,
            {
                "type": PROPOSED_EVENT,
                "dataset_id": inp.dataset_id,
                "spec_id": saved.spec_id,
                "version": saved.version,
                "status": store.DRAFT,
                "auto_acceptable": False,
                "confidence": None,
                "target_entity": doc.get("target_entity"),
            },
        )
        return EditResult(store.SAVED, saved.spec_id, saved.version)

    @activity.defn(name=HELP_SUBJECT_ACTIVITY)
    async def help_subject(self, inp: HelpInput) -> HelpSubject:
        """What DCS staff may see of a dataset a person asks them about; ``not_found`` unless it is this tenant's."""
        ctx = TenantContext(_uuid(inp.org_id, "organisation"), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        async with self.tenant_db(ctx) as conn:
            found = await store.subject(conn, _uuid(inp.dataset_id, "dataset"))
        if found is None:
            return HelpSubject(store.NOT_FOUND)
        return HelpSubject(
            "found",
            rows=found.rows,
            columns=found.columns,
            version=found.version,
            status=found.status,
            target=found.target,
            confidence=found.confidence,
            reasons=list(found.reasons),
        )

    @activity.defn(name=NORMALISE_TOOL_ACTIVITY)
    async def normalise_tool(self, inp: NormaliseInput) -> NormaliseResult:
        """``normalise_tool@v1`` for a tool name an owner typed (ADR-0129 §2): a suggestion at most, and never a
        failure for the plan's sake. The name is never logged."""
        return await normalise.suggest(self.gateway, self.ledger, inp)

    @activity.defn(name=REMEMBER_ACTIVITY)
    async def remember(self, inp: DecideInput) -> int:
        """Keep the fields of a version a person accepted in Mapping Memory; how many were written now (0 when an
        earlier attempt wrote them, the panel says not to, or the version is not accepted)."""
        ctx = TenantContext(_uuid(inp.org_id, "organisation"), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        spec_id = _uuid(inp.spec_id, "spec")
        if self.memory is None or self.index is None or not await self.config.get_bool(MAPPING_MEMORY):
            return 0
        async with self.tenant_db(ctx) as conn:
            found = await store.accepted(conn, spec_id)
        if found is None:
            return 0
        document, data = found
        rows = await asyncio.to_thread(memory.remembered, document, data, self.index.embedder)
        written = await self.memory.remember(ctx.org_id, spec_id, rows, model=memory.EMBEDDING_MODEL)
        log.info(
            "mapping memory kept",
            extra={
                "dataset_id": data.dataset_id,
                "spec_id": inp.spec_id,
                "fields": len(rows),
                "written": written,
            },
        )
        return written

    async def _recall(self, ctx: TenantContext, data: Dataset) -> Recalls | None:
        """What Mapping Memory recalls for the dataset's columns; None when it is off or the worker has none."""
        if self.memory is None or self.index is None or not await self.config.get_bool(MAPPING_MEMORY):
            return None
        shared = await self.config.get_int(MAPPING_MEMORY_SHARED)
        texts = [memory.column_text(c) for c in data.columns]
        vectors = await asyncio.to_thread(self.index.embedder.embed, texts)
        found = await self.memory.recall(
            ctx.org_id,
            [[float(v) for v in vector] for vector in vectors],
            model=memory.EMBEDDING_MODEL,
            min_similarity=memory.RECALL_MIN,
            shared_orgs=shared,
        )
        recalled = memory.recalls(data, found)
        if recalled:
            log.info(
                "mapping memory recalled",
                extra={"dataset_id": data.dataset_id, "columns": len(recalled)},
            )
        return recalled

    async def _ask(
        self,
        ctx: TenantContext,
        data: Dataset,
        classification: Classification,
        locale: Locale,
        rules: Proposal,
    ) -> Asked:
        """The model's proposal, or None and why it is not there (nothing when LLM processing is off)."""
        if await self.ledger.llm_mode(ctx.org_id) == "off":
            return Asked(None, [])
        try:
            route = await self.ledger.route(ctx.org_id)
        except RouteError as exc:
            return Asked(None, [f"the model was not asked: {exc}"])
        ask = Ask(
            org_id=ctx.org_id,
            task=TASK,
            inputs=inputs(data, classification, self.entities, locale, rules),
            route=Route(route.model, route.region, Price(route.input_per_mtok, route.output_per_mtok)),
            dataset_id=uuid.UUID(data.dataset_id),
            samples=samples(data, await self.config.get_int(SAMPLE_VALUES)),
            mask_key=await self.mask_key(ctx),
        )
        try:
            answer = await self.gateway.ask(ask)
        except LlmNotAllowedError:  # self-hosted only: no such provider yet (F2)
            return Asked(None, [])
        except PromptLeakError as exc:
            return Asked(None, [f"the model was not asked: {exc}"])
        except BudgetSpentError as exc:
            return Asked(None, [f"the model was not asked: {exc}; the version waits for review"], review=True)
        except ProviderUnavailableError as exc:
            if activity.info().attempt < MAP_ATTEMPTS:
                raise ApplicationError(
                    f"the model is unavailable ({exc.code}); asking again later", type=MODEL_UNAVAILABLE
                ) from None
            return Asked(None, [f"the model was unavailable ({exc.code}); the rule draft is used"])
        except (ModelRefusedError, InvalidAnswerError, ProviderFailedError) as exc:
            return Asked(None, [f"the model's answer is not used: {exc}"])
        agreed, differed = (
            (None, MODEL_ONLY)
            if self.calibration is None
            else self.calibration.with_model(classification.raw_confidence)
        )
        try:
            proposal = reconcile(
                answer.value,
                rules,
                model=answer.model,
                prompt=answer.prompt_version,
                dataset=data,
                entities=self.entities,
                locale=locale,
                agreed=agreed,
                differed=differed,
            )
        except (KeyError, TypeError, ValueError):
            return Asked(None, ["the model's answer is not used: it does not have the answer's shape"])
        return Asked(proposal, [])

    async def _unmapped(self, ctx: TenantContext, data: Dataset, notes: list[str]) -> MappingResult:
        async with self.tenant_db(ctx) as conn:
            opened = await store.unmapped(conn, uuid.UUID(data.dataset_id), notes)
        log.info("dataset not mapped", extra={"dataset_id": data.dataset_id})
        await self._publish(ctx, {"type": UNMAPPED_EVENT, "dataset_id": data.dataset_id})
        if opened is not None:
            await self._publish(
                ctx,
                {
                    "type": REVIEW_EVENT,
                    "review_id": str(opened),
                    "kind": store.UNMAPPED_REVIEW,
                    "dataset_id": data.dataset_id,
                },
            )
        return MappingResult(data.dataset_id, "UNMAPPED", notes=notes)

    async def _publish(self, ctx: TenantContext, event: dict[str, Any]) -> None:
        if self.publisher is not None:
            await self.publisher.publish(org_channel(ctx.tenant_id), event)
