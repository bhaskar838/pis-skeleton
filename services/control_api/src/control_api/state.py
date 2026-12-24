"""Process-wide dependencies, created once at startup and stored on ``app.state.dcs``."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, TypeVar

from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.keys import build_key_service
from control_api.mailer import Mailer, MemoryMailer, SmtpMailer
from control_api.realtime import Publisher, RedisPublisher
from control_api.settings import ControlSettings
from dcs_authz import Policy, default_policy
from dcs_common.auth import JwksCache, TokenValidator
from dcs_connector_sdk.oauth import Provider, load_providers
from dcs_vault import Vault

if TYPE_CHECKING:
    import httpx
    from mypy_boto3_s3 import S3Client
    from temporalio.client import Client

    from control_api.entitlements import Cache, Entitlements

T = TypeVar("T")


class WorkflowUnavailableError(Exception):
    """A workflow the API waits for did not answer in time, or failed: the caller may try again later."""


class WorkflowRunningError(Exception):
    """A workflow with this ID is running, and its key allows one at a time (a source's sync, ADR-0117)."""


class WorkflowStarter:
    """Lazily connects to Temporal; replaced by a fake in unit tests."""

    def __init__(self, settings: ControlSettings) -> None:
        self._settings = settings
        self._client: Client | None = None

    async def client(self) -> Client:
        if self._client is None:
            from control_api.temporal import connect

            self._client = await connect(self._settings)
        return self._client

    async def start(
        self,
        workflow: str,
        arg: object,
        *,
        workflow_id: str,
        allow_retry_failed: bool = False,
        task_queue: str | None = None,
    ) -> str:
        from temporalio.common import WorkflowIDReusePolicy
        from temporalio.exceptions import WorkflowAlreadyStartedError

        client = await self.client()
        policy = (
            WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY
            if allow_retry_failed
            else WorkflowIDReusePolicy.REJECT_DUPLICATE
        )
        try:
            handle = await client.start_workflow(
                workflow,
                arg,
                id=workflow_id,
                task_queue=task_queue or self._settings.temporal_task_queue,
                id_reuse_policy=policy,
            )
            return handle.id
        except WorkflowAlreadyStartedError:
            return workflow_id  # idempotent: the same natural key is already running / done

    async def start_exclusive(self, workflow: str, arg: object, *, workflow_id: str, task_queue: str) -> str:
        """Start a workflow whose ID serves run after run: refused with ``WorkflowRunningError`` while one with the
        ID runs, allowed again once it has closed; ``WorkflowUnavailableError`` when Temporal cannot be reached."""
        from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
        from temporalio.exceptions import WorkflowAlreadyStartedError
        from temporalio.service import RPCError

        try:
            client = await self.client()
            handle = await client.start_workflow(
                workflow,
                arg,
                id=workflow_id,
                task_queue=task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            )
        except WorkflowAlreadyStartedError:
            raise WorkflowRunningError(workflow_id) from None
        except (RPCError, OSError) as exc:
            raise WorkflowUnavailableError(workflow) from exc
        return handle.id

    async def signal_with_start(
        self,
        workflow: str,
        arg: object,
        *,
        workflow_id: str,
        signal: str,
        signal_arg: object,
        task_queue: str | None = None,
    ) -> str:
        """Signal the workflow, starting it first when it is not running (an assessment, ADR-0092): a request that
        arrives while it runs is seen by that run, and one that arrives after it starts the next.
        ``WorkflowUnavailableError`` when Temporal cannot be reached (a client that cannot connect raises
        ``RuntimeError``)."""
        from temporalio.service import RPCError

        try:
            client = await self.client()
            handle = await client.start_workflow(
                workflow,
                arg,
                id=workflow_id,
                task_queue=task_queue or self._settings.temporal_task_queue,
                start_signal=signal,
                start_signal_args=[signal_arg],
            )
        except (RPCError, OSError, RuntimeError) as exc:
            raise WorkflowUnavailableError(workflow) from exc
        return handle.id

    async def execute(
        self,
        workflow: str,
        arg: object,
        *,
        workflow_id: str,
        task_queue: str,
        result_type: type[T],
        execution_timeout: timedelta,
    ) -> T:
        """Run a short workflow and wait for its result; Temporal ends it after ``execution_timeout``. A workflow
        that fails, times out or cannot be started raises ``WorkflowUnavailableError``."""
        from temporalio.client import WorkflowFailureError
        from temporalio.service import RPCError

        client = await self.client()
        try:
            result: T = await client.execute_workflow(
                workflow,
                arg,
                id=workflow_id,
                task_queue=task_queue,
                result_type=result_type,
                execution_timeout=execution_timeout,
            )
        except (WorkflowFailureError, RPCError) as exc:
            raise WorkflowUnavailableError(workflow) from exc
        return result

    async def join(
        self,
        workflow: str,
        arg: object,
        *,
        workflow_id: str,
        task_queue: str,
        result_type: type[T],
        wait: timedelta,
        execution_timeout: timedelta,
    ) -> T | None:
        """Start a workflow whose ID serves run after run, or join the one running, and wait for its result for
        ``wait``: None when it still runs, and it goes on (a look into a large database, ADR-0154), so what it
        leaves is read later. A workflow that fails or cannot be started raises ``WorkflowUnavailableError``."""
        from temporalio.client import WorkflowFailureError
        from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
        from temporalio.service import RPCError

        try:
            client = await self.client()
            handle = await client.start_workflow(
                workflow,
                arg,
                id=workflow_id,
                task_queue=task_queue,
                result_type=result_type,
                execution_timeout=execution_timeout,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            )
            answer = asyncio.ensure_future(handle.result())
            try:
                done, _ = await asyncio.wait({answer}, timeout=wait.total_seconds())
                return await answer if done else None
            finally:
                answer.cancel()  # the waiting, never the workflow; nothing once it is done
        except (WorkflowFailureError, RPCError, OSError, RuntimeError) as exc:
            raise WorkflowUnavailableError(workflow) from exc


def build_vault(settings: ControlSettings) -> Vault | None:
    """The key service is optional for the API process: without one, only platform secrets are unavailable."""
    if settings.key_service == "local" and not settings.local_master_key.get_secret_value():
        return None
    return Vault(build_key_service(settings))


@dataclass
class AppState:
    settings: ControlSettings
    db: Database
    validator: TokenValidator
    workflows: WorkflowStarter
    publisher: Publisher
    mailer: Mailer
    policy: Policy = field(default_factory=default_policy)
    vault: Vault | None = None
    # how the tool registry is reached (ADR-0085): None is the network; tests give an in-memory registry
    tool_registry_transport: httpx.AsyncBaseTransport | None = None
    # the entitlement cache (ADR-0094): Redis; None is one in memory, for tests
    cache: Cache | None = None
    # the OAuth providers this release ships (ADR-0122), by ID; tests add their own
    oauth_providers: dict[str, Provider] = field(default_factory=load_providers)
    # the platform bucket (ADR-0127): the API writes webhook bodies to its staging prefix, and nothing else; None
    # until the first one (`object_client`)
    s3: S3Client | None = None
    config: ConfigRegistry = field(init=False)
    entitlements: Entitlements = field(init=False)

    def __post_init__(self) -> None:
        # imported here: entitlements imports the routes' code, which imports this module
        from control_api.entitlements import Entitlements, MemoryCache

        self.config = ConfigRegistry(self.db, self.settings, lambda: self.vault)
        if self.cache is None:
            self.cache = MemoryCache()
        self.entitlements = Entitlements(self.db, self.config, self.cache)
        if isinstance(self.mailer, SmtpMailer | MemoryMailer) and self.mailer.config is None:
            self.mailer.config = self.config

    def object_client(self) -> S3Client:
        """The platform bucket's client, made at first use: boto3 looks for credentials when it makes one, and the
        API starts without reaching for them."""
        if self.s3 is None:
            from control_api.infra.objectstore import build_client

            self.s3 = build_client(
                self.settings.s3_endpoint,
                self.settings.s3_access_key.get_secret_value(),
                self.settings.s3_secret_key.get_secret_value(),
                self.settings.aws_region,
            )
        return self.s3

    @classmethod
    def from_settings(cls, settings: ControlSettings) -> AppState:
        from control_api.entitlements import RedisCache

        return cls(
            settings=settings,
            db=Database(settings.control_db_url.get_secret_value()),
            validator=TokenValidator(settings.issuers(), JwksCache()),
            workflows=WorkflowStarter(settings),
            publisher=RedisPublisher(settings.redis_url),
            mailer=SmtpMailer(),
            vault=build_vault(settings),
            cache=RedisCache(settings.redis_url),
        )

    async def close(self) -> None:
        await self.db.dispose()
        await self.publisher.close()
        if self.cache is not None:
            await self.cache.close()
