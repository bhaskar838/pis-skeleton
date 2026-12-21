"""The mapping worker's wiring: the provider the deployment names, panel values only, the CBM by default, the image's
embedding model, the shipped calibration, the queue."""

from __future__ import annotations

import base64
import contextlib
import os
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from control_api.config import SecretsUnavailableError
from control_api.llm import LlmLedger
from control_api.memory import MappingMemory
from control_api.settings import ControlSettings
from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef
from dcs_common.tenant import TenantContext
from dcs_contracts.workflows import MAPPING_TASK_QUEUE
from dcs_model_gateway.providers.bedrock import BedrockProvider
from dcs_model_gateway.providers.fake import FakeProvider
from dcs_model_gateway.providers.openai_compatible import OpenAICompatibleProvider
from mapping_worker import activities as acts_module
from mapping_worker import embeddings
from mapping_worker import worker as worker_module
from mapping_worker.activities import ControlFacts
from mapping_worker.calibration import Calibration
from mapping_worker.workflows import WORKFLOWS, transform_id

BUILD_INDEX = worker_module.build_index


@pytest.fixture(autouse=True)
def built(monkeypatch: pytest.MonkeyPatch) -> list[Mapping[str, EntityDef]]:
    """The wiring tests do not embed the CBM: ``test_the_index_is_the_images_model`` does."""
    asked: list[Mapping[str, EntityDef]] = []

    def build_index(entities: Mapping[str, EntityDef]) -> str:
        asked.append(entities)
        return "index"

    monkeypatch.setattr(worker_module, "build_index", build_index)
    return asked


def settings(tmp_path: Path, **overrides: Any) -> ControlSettings:
    values: dict[str, Any] = {
        "control_db_url": "postgresql+asyncpg://dcs_control_mapping@localhost:5432/dcs_control",
        "key_service": "local",
        "local_master_key": base64.b64encode(os.urandom(32)).decode(),
        "local_key_dir": str(tmp_path),
        "aws_region": "ap-south-1",
    }
    return ControlSettings(**(values | overrides))


def test_the_provider_is_the_deployments_choice(tmp_path: Path) -> None:
    assert isinstance(worker_module.build_provider(settings(tmp_path)), FakeProvider)  # the default: no model
    assert isinstance(
        worker_module.build_provider(settings(tmp_path, llm_provider="bedrock")), BedrockProvider
    )
    endpoint = worker_module.build_provider(
        settings(
            tmp_path,
            llm_provider="openai_compatible",
            llm_base_url="https://llm.example.internal/v1",
            llm_endpoint_regions=["ap-south-1"],
            llm_api_key="sk-test",
            llm_self_hosted=True,
        )
    )
    assert isinstance(endpoint, OpenAICompatibleProvider)
    assert endpoint.regions == {"ap-south-1"} and endpoint.self_hosted and "sk-test" not in repr(endpoint)
    with pytest.raises(ValueError, match="regions"):  # an endpoint must say where its data stays
        worker_module.build_provider(
            settings(
                tmp_path, llm_provider="openai_compatible", llm_base_url="https://llm.example.internal/v1"
            )
        )


async def test_the_worker_reads_panel_values_only(
    tmp_path: Path, built: list[Mapping[str, EntityDef]]
) -> None:
    acts = worker_module.build_activities(settings(tmp_path))
    try:
        assert acts.all() == [
            acts.map_dataset,
            acts.decide_version,
            acts.record_decision,
            acts.save_edit,
            acts.help_subject,
            acts.remember,
            acts.normalise_tool,
        ]
        assert built == [acts.entities]
        assert acts.index == "index"  # type: ignore[comparison-overlap]
        assert acts.calibration == Calibration.load()  # shipped with the code (ADR-0061)
        assert isinstance(acts.ledger, LlmLedger) and isinstance(acts.org, ControlFacts)
        assert isinstance(acts.memory, MappingMemory) and acts.memory.db is acts.db
        assert acts.publisher is not None
        assert set(acts.entities) == {e.table for e in CBM.entities}  # the CBM this code was built with
        assert acts.dictionary["cbm_version"]
        with pytest.raises(SecretsUnavailableError):
            await acts.config.secret("electricals.smtp_password")  # type: ignore[attr-defined]
    finally:
        await acts.db.dispose()


def test_the_index_is_the_images_model(
    monkeypatch: pytest.MonkeyPatch, model_dir: Path, entities: dict[str, EntityDef], members: Any
) -> None:
    monkeypatch.setenv(embeddings.CACHE_ENV, str(model_dir))
    two = {name: entities[name] for name in ("membership", "invoice")}
    near = BUILD_INDEX(two).similarities(members)
    assert list(near) == ["membership", "invoice"] and near["membership"] > near["invoice"]


def test_the_worker_does_not_start_without_the_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entities: dict[str, EntityDef]
) -> None:
    monkeypatch.setenv(embeddings.CACHE_ENV, str(tmp_path))
    with pytest.raises(embeddings.ModelMissingError):
        BUILD_INDEX(entities)


async def test_a_tenant_connection_is_yielded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[TenantContext] = []

    class Rw:
        def __init__(self, *args: Any) -> None:
            pass

        @contextlib.asynccontextmanager
        async def connect(self, ctx: TenantContext) -> AsyncIterator[str]:
            opened.append(ctx)
            yield "conn"

    monkeypatch.setattr(acts_module, "TenantRw", Rw)
    acts = worker_module.build_activities(settings(tmp_path))
    try:
        ctx = TenantContext(acts_module.uuid.uuid4(), "t_abcdefghij")
        async with acts.tenant_db(ctx) as conn:
            assert conn == "conn"
        assert opened == [ctx]
    finally:
        await acts.db.dispose()


async def test_main_serves_the_mapping_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: dict[str, Any] = {}

    class FakeWorker:
        def __init__(self, client: Any, **kw: Any) -> None:
            started.update(kw, client=client)

        async def run(self) -> None:
            started["ran"] = True

    async def connect(s: ControlSettings) -> str:
        return "client"

    monkeypatch.setattr(worker_module, "get_settings", lambda: settings(tmp_path))
    monkeypatch.setattr(worker_module, "connect", connect)
    monkeypatch.setattr(worker_module, "Worker", FakeWorker)
    monkeypatch.setattr(worker_module, "setup_telemetry", lambda *a: None)
    await worker_module.main()
    assert started["client"] == "client" and started["ran"]
    assert started["task_queue"] == MAPPING_TASK_QUEUE and started["workflows"] == WORKFLOWS
    assert started["max_concurrent_activities"] == worker_module.MAX_CONCURRENT_MAPPINGS
    assert len(started["activities"]) == 7


def test_run_starts_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(worker_module.asyncio, "run", lambda coro: seen.append(coro) or coro.close())
    worker_module.run()
    assert len(seen) == 1


def test_a_load_has_one_workflow_per_version() -> None:
    assert (
        transform_id("0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c")
        == "transform-0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c"
    )
