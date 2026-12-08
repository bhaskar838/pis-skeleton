"""The Model Gateway: the one way DCS asks a model anything (plan D3, ADR-0048).

``ModelGateway.ask`` does, in order:

1. **Policy.** The organisation's ``llm_processing`` mode, after the platform switch (``fuel_lines.llm_enabled``):
   ``off`` refuses, ``self_hosted_only`` refuses unless the provider is self-hosted (none is yet, F2). The caller
   then uses templates and rules only.
2. **Prompt.** The task's prompt file (latest version unless one is named), filled with the inputs. Inputs must
   already be masked by the caller until the gateway masks them itself (P2-T3b, D6).
3. **Call.** One model turn through the provider, in the tenant's region (the route).
4. **Check.** The answer is validated against the prompt's schema. A refusal ends here. An answer that does not fit
   gets one repair turn listing the problems; a second one that does not fit is :class:`InvalidAnswerError`.
5. **Meter.** Every provider call, whatever its outcome, becomes one ``llm_call`` row: task, prompt version,
   provider, model, region, attempt, status, tokens, cost and latency. Never prompt or answer text. If the meter
   cannot write, the error propagates: a call that cannot be counted is not trusted.
"""

from __future__ import annotations

import dataclasses
import logging
import time
import uuid
from collections.abc import Callable
from typing import Protocol

from dcs_contracts.llm import LlmCall, LlmCallStatus, LlmMode
from dcs_model_gateway import answers
from dcs_model_gateway.errors import InvalidAnswerError, LlmNotAllowedError, ModelRefusedError, ProviderError
from dcs_model_gateway.providers.base import Provider
from dcs_model_gateway.registry import Prompt, PromptRegistry, builtin
from dcs_model_gateway.types import Answer, Ask, ModelReply, ModelRequest, Repair

log = logging.getLogger(__name__)


class Policy(Protocol):
    async def llm_mode(self, org_id: uuid.UUID) -> LlmMode:
        """The mode in force for the organisation, with the platform switch applied."""
        ...


class Meter(Protocol):
    async def record(self, call: LlmCall) -> None: ...


class ModelGateway:
    def __init__(
        self,
        provider: Provider,
        policy: Policy,
        meter: Meter,
        prompts: PromptRegistry | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.provider = provider
        self._policy = policy
        self._meter = meter
        self._prompts = prompts or builtin()
        self._clock = clock

    async def ask(self, ask: Ask) -> Answer:
        mode = await self._policy.llm_mode(ask.org_id)
        if mode == "off" or (mode == "self_hosted_only" and not self.provider.self_hosted):
            raise LlmNotAllowedError(mode)
        prompt = self._prompts.get(ask.task, ask.version)
        system, user = prompt.render(ask.inputs)
        request = ModelRequest(
            model=ask.route.model,
            region=ask.route.region,
            system=system,
            user=user,
            tool_description=prompt.description,
            schema=prompt.schema,
            max_output_tokens=prompt.max_output_tokens,
            temperature=prompt.temperature,
        )
        tokens_in = tokens_out = cost = 0
        for attempt in (1, 2):
            reply, latency_ms = await self._call(ask, prompt, request, attempt)
            tokens_in, tokens_out = tokens_in + reply.tokens_in, tokens_out + reply.tokens_out
            call_cost = ask.route.price.cost_micros(reply.tokens_in, reply.tokens_out)
            cost += call_cost
            if reply.stop == "refused":
                await self._record(ask, prompt, attempt, "refused", reply, call_cost, latency_ms)
                raise ModelRefusedError
            value, problems = answers.check(prompt.validator, reply)
            status: LlmCallStatus = "invalid" if problems else "ok"
            await self._record(ask, prompt, attempt, status, reply, call_cost, latency_ms)
            if not problems:
                return Answer(value, prompt.id, ask.route.model, attempt, tokens_in, tokens_out, cost)
            if attempt == 2:
                raise InvalidAnswerError(problems)
            request = dataclasses.replace(request, repair=Repair(reply, problems))
        raise AssertionError("unreachable")  # pragma: no cover

    async def _call(
        self, ask: Ask, prompt: Prompt, request: ModelRequest, attempt: int
    ) -> tuple[ModelReply, int]:
        started = self._clock()
        try:
            reply = await self.provider.complete(request)
        except ProviderError as exc:
            row = self._row(ask, prompt, attempt, "error", 0, 0, 0, self._since(started), exc.code)
            await self._meter.record(row)
            log.warning(
                "llm call failed",
                extra={
                    "task": prompt.id,
                    "provider": self.provider.name,
                    "attempt": attempt,
                    "error": exc.code,
                },
            )
            raise
        return reply, self._since(started)

    def _since(self, started: float) -> int:
        return round((self._clock() - started) * 1000)

    async def _record(
        self,
        ask: Ask,
        prompt: Prompt,
        attempt: int,
        status: LlmCallStatus,
        reply: ModelReply,
        cost: int,
        latency_ms: int,
    ) -> None:
        row = self._row(
            ask, prompt, attempt, status, reply.tokens_in, reply.tokens_out, cost, latency_ms, None
        )
        await self._meter.record(row)
        log.info(
            "llm call",
            extra={
                "task": prompt.id,
                "provider": row.provider,
                "model": row.model,
                "region": row.region,
                "attempt": attempt,
                "status": status,
                "tokens_in": row.tokens_in,
                "tokens_out": row.tokens_out,
                "cost_micros": cost,
                "latency_ms": latency_ms,
            },
        )

    def _row(
        self,
        ask: Ask,
        prompt: Prompt,
        attempt: int,
        status: LlmCallStatus,
        tokens_in: int,
        tokens_out: int,
        cost: int,
        latency_ms: int,
        error: str | None,
    ) -> LlmCall:
        return LlmCall(
            org_id=ask.org_id,
            task=prompt.task,
            prompt_version=prompt.id,
            provider=self.provider.name,
            model=ask.route.model,
            region=ask.route.region,
            attempt=attempt,
            status=status,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_micros=cost,
            latency_ms=latency_ms,
            dataset_id=ask.dataset_id,
            error=error,
        )
