"""mapping-worker: profiled datasets become Mapping Spec versions, on task queue ``mapping`` (P2-T6a2, ADR-0050).

The only process with the Model Gateway (plan D3). Least privilege: the Control DB as ``dcs_control_mapping`` (tenant
keys and ``_rw`` credentials, panel values, the organisation's locale and LLM consent, the ``llm_call`` meter), the
key service to open those credentials, Temporal and Redis. No object store: it reads profiles, never rows.

The provider is a deployment choice (``DCS_LLM_PROVIDER``): ``fake`` answers with the rule draft (dev and CI, no
model, no cost); ``bedrock`` calls the panel's mapping model in the organisation's own region, with the container's
AWS credentials; ``openai_compatible`` calls an OpenAI-compatible endpoint (``DCS_LLM_BASE_URL``) for the regions it
serves (``DCS_LLM_ENDPOINT_REGIONS``), with ``DCS_LLM_API_KEY`` (ADR-0056). The ledger is the gateway's policy, meter
and response cache.

The embedding model is part of the image (``DCS_EMBEDDING_MODEL_DIR``, ADR-0060): the worker embeds the CBM when it
starts, and does not start without the model. The confidence calibration ships with the code (ADR-0061).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping

from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.worker import Worker

from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.keys import build_key_service
from control_api.llm import LlmLedger
from control_api.memory import MappingMemory
from control_api.realtime import RedisPublisher
from control_api.settings import ControlSettings, get_settings
from control_api.temporal import connect
from dcs_cbm.model import EntityDef
from dcs_common.logging import configure_logging
from dcs_common.telemetry import setup_telemetry
from dcs_contracts.workflows import MAPPING_TASK_QUEUE
from dcs_model_gateway import ModelGateway, builtin
from dcs_model_gateway.providers.base import Provider
from dcs_model_gateway.providers.bedrock import BedrockProvider
from dcs_model_gateway.providers.fake import FakeProvider
from dcs_model_gateway.providers.openai_compatible import OpenAICompatibleProvider
from dcs_model_gateway.types import ModelReply, ModelRequest
from dcs_vault import Vault
from mapping_worker import embeddings, normalise
from mapping_worker.activities import ControlFacts, MappingActivities, cbm_entities
from mapping_worker.calibration import Calibration
from mapping_worker.prompting import echo_draft
from mapping_worker.similarity import EntityIndex
from mapping_worker.workflows import WORKFLOWS

log = logging.getLogger(__name__)

MAX_CONCURRENT_MAPPINGS = 8  # mostly waiting for the model; each holds one tenant connection at a time


def build_provider(settings: ControlSettings) -> Provider:
    if settings.llm_provider == "bedrock":
        return BedrockProvider()
    if settings.llm_provider == "openai_compatible":
        key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else None
        return OpenAICompatibleProvider(
            settings.llm_base_url,
            settings.llm_endpoint_regions,
            api_key=key,
            self_hosted=settings.llm_self_hosted,
        )
    return FakeProvider(dev_model)


def dev_model(request: ModelRequest) -> ModelReply:
    """The fake provider's answers in dev and CI: each task's stand-in, never a model's judgement."""
    if request.tool_description == builtin().get(normalise.TASK).description:
        return normalise.dev_answer(request)
    return echo_draft(request)


def build_index(entities: Mapping[str, EntityDef]) -> EntityIndex:
    """The CBM embedded with the image's model; ``ModelMissingError`` when the model is not there."""
    return EntityIndex(embeddings.Embedder(embeddings.default_dir()), entities)


def build_activities(settings: ControlSettings) -> MappingActivities:
    db = Database(settings.control_db_url.get_secret_value(), pool_size=2)
    # Panel values only: this role cannot read sealed platform secrets, and the worker needs none.
    config = ConfigRegistry(db, settings, lambda: None, values_only=True)
    ledger = LlmLedger(db, config)
    entities = cbm_entities()
    return MappingActivities(
        settings,
        db,
        Vault(build_key_service(settings)),
        config,
        ledger,
        ModelGateway(build_provider(settings), policy=ledger, meter=ledger, cache=ledger),
        ControlFacts(db),
        RedisPublisher(settings.redis_url),
        entities,
        index=build_index(entities),
        calibration=Calibration.load(),
        memory=MappingMemory(db),
    )


async def main() -> None:
    settings = get_settings()
    configure_logging("mapping-worker", settings.log_level)
    setup_telemetry(settings, "mapping-worker")
    client = await connect(settings)
    worker = Worker(
        client,
        task_queue=MAPPING_TASK_QUEUE,
        workflows=WORKFLOWS,
        activities=build_activities(settings).all(),
        interceptors=[TracingInterceptor()],
        max_concurrent_activities=MAX_CONCURRENT_MAPPINGS,
    )
    log.info(
        "mapping-worker started", extra={"task_queue": MAPPING_TASK_QUEUE, "provider": settings.llm_provider}
    )
    await worker.run()


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
