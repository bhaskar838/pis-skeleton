"""``MappingWorkflow`` on a real Temporal test server (time-skipping), with stub activities: a new version is dry-run
and decided, an accepted one starts its load, a draft or an earlier version does not, a dry run that cannot run is
decided all the same and leaves a draft, the version ID survives a retry, a refusal is not retried. A person's
accepted version is loaded once and then remembered, and a failure to remember changes neither; nothing else is
loaded or remembered. One that replaced a live version starts a replay instead of a load (P2-T13b2). A person's edit
is saved, then dry-run and decided by a workflow the edit does not wait for. A request for the DCS team's help gets
what staff may see of the dataset, and the activity is retried while the database is away (P2-T13d3)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from typing import Any

import pytest
from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from dcs_contracts.workflows import (
    DECIDE_VERSION_ACTIVITY,
    DRY_RUN_ACTIVITY,
    DRY_RUN_TASK_QUEUE,
    HELP_SUBJECT_ACTIVITY,
    LOAD_DATASET_ACTIVITY,
    MAP_DATASET_ACTIVITY,
    MAPPING_DECISION_WORKFLOW,
    MAPPING_EDIT_WORKFLOW,
    MAPPING_HELP_WORKFLOW,
    MAPPING_TASK_QUEUE,
    MAPPING_WORKFLOW,
    NORMALISE_TOOL_ACTIVITY,
    NORMALISE_TOOL_WORKFLOW,
    RECORD_DECISION_ACTIVITY,
    REMEMBER_ACTIVITY,
    REPLAY_ACTIVITY,
    SAVE_EDIT_ACTIVITY,
    TRANSFORM_TASK_QUEUE,
    CatalogChoice,
    DecideInput,
    DecisionInput,
    DecisionResult,
    DryRunInput,
    DryRunResult,
    EditInput,
    EditResult,
    HelpInput,
    HelpSubject,
    MapDatasetInput,
    MappingInput,
    MappingResult,
    NormaliseInput,
    NormaliseResult,
    ReplayInput,
    ReplayResult,
    TransformInput,
    TransformResult,
)
from mapping_worker.activities import MODEL_UNAVAILABLE, WAITING, refused
from mapping_worker.workflows import (
    PARENT_WAITS,
    REMEMBER_RETRY,
    WORKFLOWS,
    check_id,
    replay_id,
    transform_id,
)
from transform_worker.activities import refused as transform_refused
from transform_worker.workflows import WORKFLOWS as TRANSFORM_WORKFLOWS

pytestmark = pytest.mark.integration

PASSED = DryRunResult("", True, 6)
FAILED = DryRunResult("", False, 6, ["keys_unique: 1 row without a source key"])


@pytest.fixture
async def env() -> AsyncIterator[WorkflowEnvironment]:
    """A test server for each test: one that has started a load (a child workflow) skips no more time, so the next
    test would wait out its retries."""
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


def mapping_input() -> MappingInput:
    return MappingInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()))


@dataclass
class Run:
    result: Any
    workflow_id: str
    maps: list[MapDatasetInput] = field(default_factory=list)
    dry_runs: list[DryRunInput] = field(default_factory=list)
    decides: list[DecideInput] = field(default_factory=list)
    loads: list[TransformInput] = field(default_factory=list)
    remembers: list[DecideInput] = field(default_factory=list)
    replays: list[ReplayInput] = field(default_factory=list)
    saves: list[EditInput] = field(default_factory=list)


async def run(
    env: WorkflowEnvironment,
    inp: MappingInput,
    status: str = "DRAFT",
    *,
    created: bool = True,
    fail: list[BaseException] | None = None,
    dry_run: DryRunResult | BaseException = PASSED,
    decided: str = "AUTO_ACCEPTED",
    waits: int = 0,
) -> Run:
    """The workflow with stub activities: the mapping gives ``status``, the dry run ``dry_run`` and the decision
    ``decided``; the load does nothing. ``waits``: how often the mapping answers first that a table this one refers
    to is still to be mapped, as long as it may."""
    calls = Run(None, f"mapping-{inp.dataset_id}")
    fail = fail or []

    @activity.defn(name=MAP_DATASET_ACTIVITY)
    async def map_dataset(req: MapDatasetInput) -> MappingResult:
        calls.maps.append(req)
        if fail:
            raise fail.pop(0)
        if req.wait and len(calls.maps) <= waits:
            return MappingResult(req.dataset_id, WAITING)
        return MappingResult(
            req.dataset_id, status, req.spec_id, 1, 1.0, "rules:names@1", created, ["compiled"]
        )

    @activity.defn(name=DRY_RUN_ACTIVITY)
    async def dry_run_spec(req: DryRunInput) -> DryRunResult:
        calls.dry_runs.append(req)
        if isinstance(dry_run, BaseException):
            raise dry_run
        return DryRunResult(req.spec_id, dry_run.passed, dry_run.sample_rows, dry_run.problems)

    @activity.defn(name=DECIDE_VERSION_ACTIVITY)
    async def decide_version(req: DecideInput) -> str:
        calls.decides.append(req)
        return decided

    @activity.defn(name=LOAD_DATASET_ACTIVITY)
    async def load_dataset(req: TransformInput) -> TransformResult:
        calls.loads.append(req)
        return TransformResult(req.spec_id, inp.dataset_id, [])

    queue = f"q-{uuid.uuid4().hex[:8]}"
    async with (
        Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[map_dataset, decide_version]),
        Worker(
            env.client,
            task_queue=TRANSFORM_TASK_QUEUE,
            workflows=TRANSFORM_WORKFLOWS,
            activities=[load_dataset],
        ),
        Worker(env.client, task_queue=DRY_RUN_TASK_QUEUE, activities=[dry_run_spec]),
    ):
        try:
            calls.result = await env.client.execute_workflow(
                MAPPING_WORKFLOW, inp, id=calls.workflow_id, task_queue=queue, result_type=MappingResult
            )
        except WorkflowFailureError as exc:
            calls.result = exc
            return calls
        if calls.result.created and calls.result.status == "AUTO_ACCEPTED":
            await env.client.get_workflow_handle(transform_id(calls.result.spec_id)).result()
    return calls


async def children(env: WorkflowEnvironment, workflow_id: str) -> int:
    history = await env.client.get_workflow_handle(workflow_id).fetch_history()
    started = EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED
    return sum(1 for e in history.events if e.event_type == started)


async def test_a_new_version_is_dry_run_decided_and_loaded(env: WorkflowEnvironment) -> None:
    inp = mapping_input()
    calls = await run(env, inp)
    [call] = calls.maps
    assert (call.org_id, call.tenant_id, call.dataset_id) == (inp.org_id, inp.tenant_id, inp.dataset_id)
    uuid.UUID(call.spec_id)  # the workflow made the version's ID
    assert calls.dry_runs == [DryRunInput(inp.org_id, inp.tenant_id, call.spec_id)]
    assert calls.decides == [DecideInput(inp.org_id, inp.tenant_id, call.spec_id)]
    assert (calls.result.status, calls.result.spec_id, calls.result.problems) == (
        "AUTO_ACCEPTED",
        call.spec_id,
        ["compiled"],
    )
    assert calls.loads == [TransformInput(inp.org_id, inp.tenant_id, call.spec_id)]
    assert await children(env, calls.workflow_id) == 1


async def test_a_failed_dry_run_leaves_a_draft(env: WorkflowEnvironment) -> None:
    calls = await run(env, mapping_input(), dry_run=FAILED, decided="DRAFT")
    assert len(calls.decides) == 1  # the decision reads the stored dry run
    assert calls.result.status == "DRAFT"
    assert calls.result.problems == ["compiled", "keys_unique: 1 row without a source key"]
    assert calls.loads == [] and await children(env, calls.workflow_id) == 0


@pytest.mark.parametrize(
    ("error", "problem"),
    [
        (
            transform_refused("/source_pk: column 'id' is not in the dataset"),
            "the dry run could not run: /source_pk: column 'id' is not in the dataset",
        ),
        (
            ApplicationError("the object store is unreachable"),
            "the dry run did not finish; the version waits for review",
        ),
    ],
)
async def test_a_dry_run_that_cannot_run_leaves_a_draft(
    env: WorkflowEnvironment, error: BaseException, problem: str
) -> None:
    inp = mapping_input()
    calls = await run(env, inp, dry_run=error, decided="DRAFT")
    assert len(calls.dry_runs) == (1 if "could not run" in problem else 4)  # a refusal is not retried
    # Decided all the same (REVIEW_PATCH): the draft's review item opens.
    assert calls.decides == [DecideInput(inp.org_id, inp.tenant_id, calls.result.spec_id)]
    assert calls.loads == []
    assert (calls.result.status, calls.result.problems) == ("DRAFT", ["compiled", problem])


@pytest.mark.parametrize(
    ("status", "created"), [("AUTO_ACCEPTED", False), ("ACCEPTED", False), ("DRAFT", False)]
)
async def test_an_earlier_version_is_returned_as_it_is(
    env: WorkflowEnvironment, status: str, created: bool
) -> None:
    """An earlier run's version was dry-run, decided and loaded by that run (or by the Workbench)."""
    calls = await run(env, mapping_input(), status, created=created)
    assert (calls.result.status, calls.result.created) == (status, created)
    assert calls.dry_runs == [] and calls.decides == [] and calls.loads == []
    assert await children(env, calls.workflow_id) == 0


async def test_a_version_accepted_before_dry_runs_existed_is_loaded(env: WorkflowEnvironment) -> None:
    """A mapping stored before P2-T7b as ``AUTO_ACCEPTED`` (an attempt that died after storing it) still loads."""
    calls = await run(env, mapping_input(), "AUTO_ACCEPTED")
    assert calls.dry_runs == [] and calls.decides == []
    assert len(calls.loads) == 1


@pytest.mark.parametrize(("waits", "asked"), [(0, 1), (3, 4), (99, len(PARENT_WAITS) + 1)])
async def test_a_table_is_mapped_once_those_it_refers_to_are(
    env: WorkflowEnvironment, waits: int, asked: int
) -> None:
    """ADR-0193: asked again while a table it refers to is still to be mapped, for the version it was first asked
    for; after a quarter of an hour the last time without waiting."""
    started = await env.get_current_time()
    calls = await run(env, mapping_input(), waits=waits)
    assert len(calls.maps) == asked and len({c.spec_id for c in calls.maps}) == 1
    assert [c.wait for c in calls.maps] == [True] * min(asked, len(PARENT_WAITS)) + [False] * (waits == 99)
    assert calls.result.status == "AUTO_ACCEPTED" and len(calls.loads) == 1
    waited = (await env.get_current_time() - started).total_seconds()
    assert waited >= sum(PARENT_WAITS[:waits]) and 14 * 60 <= sum(PARENT_WAITS) <= 16 * 60


async def test_a_retry_keeps_the_version_id(env: WorkflowEnvironment) -> None:
    busy = ApplicationError("the model is unavailable (ThrottlingException)", type=MODEL_UNAVAILABLE)
    calls = await run(env, mapping_input(), fail=[busy], dry_run=FAILED, decided="DRAFT")
    assert len(calls.maps) == 2 and calls.maps[0].spec_id == calls.maps[1].spec_id == calls.result.spec_id
    assert calls.dry_runs[0].spec_id == calls.result.spec_id


async def test_a_refusal_is_not_retried(env: WorkflowEnvironment) -> None:
    calls = await run(env, mapping_input(), fail=[refused("the dataset is not committed and profiled")])
    assert isinstance(calls.result, WorkflowFailureError)
    assert len(calls.maps) == 1 and calls.dry_runs == [] and calls.loads == []


async def decide_run(
    env: WorkflowEnvironment, inp: DecisionInput, answer: DecisionResult, *, forgets: bool = False
) -> Run:
    """``MappingDecisionWorkflow`` with a stub decision that answers ``answer``; the load does nothing, and Mapping
    Memory fails every time when ``forgets``."""
    calls = Run(None, f"decision-{uuid.uuid4().hex[:8]}")

    @activity.defn(name=REMEMBER_ACTIVITY)
    async def remember(req: DecideInput) -> int:
        calls.remembers.append(req)
        if forgets:
            raise RuntimeError("the Control DB is away")
        return 3

    @activity.defn(name=RECORD_DECISION_ACTIVITY)
    async def record_decision(req: DecisionInput) -> DecisionResult:
        assert req == inp
        return answer

    @activity.defn(name=LOAD_DATASET_ACTIVITY)
    async def load_dataset(req: TransformInput) -> TransformResult:
        calls.loads.append(req)
        return TransformResult(req.spec_id, answer.dataset_id, [])

    @activity.defn(name=REPLAY_ACTIVITY)
    async def replay(req: ReplayInput) -> ReplayResult:
        calls.replays.append(req)
        return ReplayResult("1.0.1", None, 4, [])

    queue = f"q-{uuid.uuid4().hex[:8]}"
    async with (
        Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[record_decision, remember]),
        Worker(
            env.client,
            task_queue=TRANSFORM_TASK_QUEUE,
            workflows=TRANSFORM_WORKFLOWS,
            activities=[load_dataset, replay],
        ),
    ):
        calls.result = await env.client.execute_workflow(
            MAPPING_DECISION_WORKFLOW, inp, id=calls.workflow_id, task_queue=queue, result_type=DecisionResult
        )
        if await children(env, calls.workflow_id):
            rebuilds = answer.superseded or answer.rebuild_from
            child = replay_id(inp.spec_id) if rebuilds else transform_id(inp.spec_id)
            await env.client.get_workflow_handle(child).result()
    return calls


async def test_an_accepted_version_is_loaded_once(env: WorkflowEnvironment) -> None:
    spec_id, dataset_id = str(uuid.uuid4()), str(uuid.uuid4())
    inp = DecisionInput(str(uuid.uuid4()), "t_abcdefghij", spec_id, "accept", str(uuid.uuid4()))
    answer = DecisionResult(spec_id, "decided", "ACCEPTED", dataset_id, 1)
    first = await decide_run(env, inp, answer)
    assert first.result == answer
    assert first.loads == [TransformInput(inp.org_id, inp.tenant_id, spec_id)]
    assert first.remembers == [DecideInput(inp.org_id, inp.tenant_id, spec_id)]
    # Decided again (a retried request finds its own decision): the load that ran is not run again; remembering
    # is asked again and writes nothing twice (the activity's test).
    again = await decide_run(env, inp, answer)
    assert again.result == answer and again.loads == [] and len(again.remembers) == 1


async def test_a_version_that_replaced_a_live_one_rebuilds_core(env: WorkflowEnvironment) -> None:
    """ADR-0072: not a load over the old version's rows, but a replay from the dataset's batch on, once."""
    spec_id, batch = str(uuid.uuid4()), str(uuid.uuid4())
    person = str(uuid.uuid4())
    inp = DecisionInput(str(uuid.uuid4()), "t_abcdefghij", spec_id, "accept", person)
    answer = DecisionResult(spec_id, "decided", "ACCEPTED", str(uuid.uuid4()), 2, str(uuid.uuid4()), batch)
    first = await decide_run(env, inp, answer)
    assert first.result == answer and first.loads == []
    assert first.replays == [ReplayInput(inp.org_id, inp.tenant_id, f"user:{person}", None, batch)]
    assert first.remembers == [DecideInput(inp.org_id, inp.tenant_id, spec_id)]
    again = await decide_run(env, inp, answer)  # a retried request: the replay that ran is not run again
    assert again.replays == [] and again.loads == []


@pytest.mark.parametrize("superseded", ["", str(uuid.uuid4())])
async def test_a_decision_that_reaches_other_tables_rebuilds_from_the_first_of_them(
    env: WorkflowEnvironment, superseded: str
) -> None:
    """ADR-0193: the rows that refer to the accepted table's were loaded before it, from an earlier batch."""
    spec_id, person, earlier = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    inp = DecisionInput(str(uuid.uuid4()), "t_abcdefghij", spec_id, "accept", person)
    answer = DecisionResult(
        spec_id, "decided", "ACCEPTED", str(uuid.uuid4()), 1, superseded, str(uuid.uuid4()), earlier
    )
    calls = await decide_run(env, inp, answer)
    assert calls.replays == [ReplayInput(inp.org_id, inp.tenant_id, f"user:{person}", None, earlier)]
    assert calls.loads == [] and len(calls.remembers) == 1


async def test_a_failure_to_remember_leaves_the_decision_and_its_load(env: WorkflowEnvironment) -> None:
    spec_id = str(uuid.uuid4())
    inp = DecisionInput(str(uuid.uuid4()), "t_abcdefghij", spec_id, "accept", str(uuid.uuid4()))
    answer = DecisionResult(spec_id, "decided", "ACCEPTED", str(uuid.uuid4()), 1)
    calls = await decide_run(env, inp, answer, forgets=True)
    assert calls.result == answer and len(calls.loads) == 1
    assert len(calls.remembers) == REMEMBER_RETRY.maximum_attempts  # retried, then given up


@pytest.mark.parametrize(
    "answer",
    [
        DecisionResult("s", "decided", "REJECTED", "d", 1),
        DecisionResult("s", "not_found"),
        DecisionResult("s", "not_decidable", "ACCEPTED", "d", 1),
        DecisionResult("s", "live_version", "DRAFT", "d", 2),
    ],
)
async def test_nothing_else_is_loaded(env: WorkflowEnvironment, answer: DecisionResult) -> None:
    inp = DecisionInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), "reject", str(uuid.uuid4()))
    calls = await decide_run(env, inp, answer)
    assert calls.result == answer and calls.loads == [] and calls.remembers == []
    assert await children(env, calls.workflow_id) == 0


async def edit_run(
    env: WorkflowEnvironment,
    inp: EditInput,
    answer: EditResult,
    *,
    fail: list[BaseException] | None = None,
    dry_run: DryRunResult | BaseException = PASSED,
) -> Run:
    """``MappingEditWorkflow`` with a stub save that answers ``answer`` (its spec ID is the one the workflow made),
    then the check it starts, with stub dry run and decision."""
    calls = Run(None, f"edit-{uuid.uuid4().hex[:8]}")
    fail = fail or []

    @activity.defn(name=SAVE_EDIT_ACTIVITY)
    async def save_edit(req: EditInput) -> EditResult:
        calls.saves.append(req)
        if fail:
            raise fail.pop(0)
        return EditResult(answer.outcome, req.spec_id if answer.outcome == "saved" else "", answer.version)

    @activity.defn(name=DRY_RUN_ACTIVITY)
    async def dry_run_spec(req: DryRunInput) -> DryRunResult:
        calls.dry_runs.append(req)
        if isinstance(dry_run, BaseException):
            raise dry_run
        return DryRunResult(req.spec_id, dry_run.passed, dry_run.sample_rows, dry_run.problems)

    @activity.defn(name=DECIDE_VERSION_ACTIVITY)
    async def decide_version(req: DecideInput) -> str:
        calls.decides.append(req)
        return "DRAFT"

    async with (
        Worker(
            env.client,
            task_queue=MAPPING_TASK_QUEUE,
            workflows=WORKFLOWS,
            activities=[save_edit, decide_version],
        ),
        Worker(env.client, task_queue=DRY_RUN_TASK_QUEUE, activities=[dry_run_spec]),
    ):
        calls.result = await env.client.execute_workflow(
            MAPPING_EDIT_WORKFLOW,
            inp,
            id=calls.workflow_id,
            task_queue=MAPPING_TASK_QUEUE,
            result_type=EditResult,
        )
        if calls.result.outcome == "saved":
            await env.client.get_workflow_handle(check_id(calls.result.spec_id)).result()
    return calls


def edit_input() -> EditInput:
    spec = {"target_entity": "person", "source_pk": 'col("id")', "fields": {}}
    return EditInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), 2, spec, str(uuid.uuid4()))


async def test_an_edit_is_saved_then_dry_run_and_decided(env: WorkflowEnvironment) -> None:
    inp = edit_input()
    calls = await edit_run(
        env, inp, EditResult("saved", version=3), fail=[RuntimeError("the database is away")]
    )
    [first, retried] = calls.saves
    assert first.spec_id and retried.spec_id == first.spec_id  # the retry writes the same version
    assert retried == EditInput(**{**inp.__dict__, "spec_id": first.spec_id})
    assert calls.result == EditResult("saved", first.spec_id, 3)
    assert calls.dry_runs == [DryRunInput(inp.org_id, inp.tenant_id, first.spec_id)]
    assert calls.decides == [DecideInput(inp.org_id, inp.tenant_id, first.spec_id)]


async def test_an_edit_whose_dry_run_cannot_run_is_decided_all_the_same(env: WorkflowEnvironment) -> None:
    calls = await edit_run(
        env, edit_input(), EditResult("saved", version=3), dry_run=transform_refused("no Bronze part")
    )
    assert len(calls.dry_runs) == 1 and len(calls.decides) == 1  # the review item says why


@pytest.mark.parametrize(
    "answer",
    [EditResult("not_found"), EditResult("conflict", version=5), EditResult("invalid", problems=["/x"])],
)
async def test_an_edit_that_is_not_saved_is_not_checked(env: WorkflowEnvironment, answer: EditResult) -> None:
    calls = await edit_run(env, edit_input(), answer)
    assert calls.result.outcome == answer.outcome and calls.dry_runs == [] and calls.decides == []
    assert await children(env, calls.workflow_id) == 0


async def test_a_request_for_help_gets_what_staff_may_see(env: WorkflowEnvironment) -> None:
    inp = HelpInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()))
    asked: list[HelpInput] = []
    answer = HelpSubject(
        "found", rows=12, columns=3, version=2, status="DRAFT", target="person", reasons=["edited"]
    )

    @activity.defn(name=HELP_SUBJECT_ACTIVITY)
    async def help_subject(req: HelpInput) -> HelpSubject:
        asked.append(req)
        if len(asked) == 1:
            raise RuntimeError("the database is away")
        return answer

    async with Worker(
        env.client, task_queue=MAPPING_TASK_QUEUE, workflows=WORKFLOWS, activities=[help_subject]
    ):
        result = await env.client.execute_workflow(
            MAPPING_HELP_WORKFLOW,
            inp,
            id=f"help-{uuid.uuid4().hex[:8]}",
            task_queue=MAPPING_TASK_QUEUE,
            result_type=HelpSubject,
        )
    assert result == answer and asked == [inp, inp]


async def test_a_tool_name_is_asked_about_once_and_never_retried(env: WorkflowEnvironment) -> None:
    """control-api waits three seconds for the answer (ADR-0129 §4): a failed attempt ends the workflow."""
    inp = NormaliseInput(
        str(uuid.uuid4()), "t_abcdefghij", "Zoho Bks", [CatalogChoice("zoho_books", "Zoho Books")]
    )
    asked: list[NormaliseInput] = []

    @activity.defn(name=NORMALISE_TOOL_ACTIVITY)
    async def normalise_tool(req: NormaliseInput) -> NormaliseResult:
        asked.append(req)
        if req.name == "boom":
            raise RuntimeError("the gateway is away")
        return NormaliseResult("matched", "zoho_books")

    async with Worker(
        env.client, task_queue=MAPPING_TASK_QUEUE, workflows=WORKFLOWS, activities=[normalise_tool]
    ):
        result = await env.client.execute_workflow(
            NORMALISE_TOOL_WORKFLOW,
            inp,
            id=f"normalise-{uuid.uuid4().hex[:8]}",
            task_queue=MAPPING_TASK_QUEUE,
            result_type=NormaliseResult,
        )
        assert result == NormaliseResult("matched", "zoho_books") and asked == [inp]
        with pytest.raises(WorkflowFailureError):
            await env.client.execute_workflow(
                NORMALISE_TOOL_WORKFLOW,
                replace(inp, name="boom"),
                id=f"normalise-{uuid.uuid4().hex[:8]}",
                task_queue=MAPPING_TASK_QUEUE,
                result_type=NormaliseResult,
            )
    assert len(asked) == 2
