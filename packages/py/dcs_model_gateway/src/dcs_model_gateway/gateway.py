"""The Model Gateway: the one way DCS asks a model anything (plan D3, ADR-0048).

``ModelGateway.ask`` does, in order:

1. **Policy.** The organisation's ``llm_processing`` mode, after the platform switch (``fuel_lines.llm_enabled``):
   ``off`` refuses, ``self_hosted_only`` refuses unless the provider is self-hosted (none is yet, F2). The caller
   then uses templates and rules only.
2. **Prompt.** The task's prompt file (latest version unless one is named), filled with the inputs. Inputs are
   metadata; cell values come only as ``Ask.samples``, which the gateway masks into the prompt's ``samples`` input
   with the tenant's key (``masking``, D6, ADR-0055).
3. **Scan.** The rendered prompt is scanned for personal data: e-mail addresses, phone numbers, GSTINs, PANs, Aadhaar
   and IPv4 addresses, and the raw values of the personal and sensitive columns. A finding is
   :class:`PromptLeakError` and nothing is sent; the caller uses templates and rules only.
4. **Cache.** The same prompt's answer for the same organisation and model, if the response cache has it and it still
   fits the schema: no call, no cost (ADR-0056). The key is a hash of the prompt version, the model and the rendered,
   masked text.
5. **Budget.** The organisation's monthly budget (``fuel_lines.llm_monthly_budget_usd``): when it is spent,
   :class:`BudgetSpentError` and nothing is sent; the caller sends the dataset to review.
6. **Call.** One model turn through the provider, in the tenant's region (the route).
7. **Check.** The answer is validated against the prompt's schema. A refusal ends here. An answer that does not fit
   gets one repair turn listing the problems; a second one that does not fit is :class:`InvalidAnswerError`.
8. **Meter.** Every provider call, whatever its outcome, becomes one ``llm_call`` row: task, prompt version,
   provider, model, region, attempt, status, tokens, cost and latency. Never prompt or answer text. If the meter
   cannot write, the error propagates: a call that cannot be counted is not trusted. A valid answer goes into the
   response cache.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any, Protocol

from dcs_contracts.llm import LlmCall, LlmCallStatus, LlmMode
from dcs_model_gateway import answers
from dcs_model_gateway.errors import (
    BudgetSpentError,
    InvalidAnswerError,
    LlmNotAllowedError,
    ModelRefusedError,
    PromptError,
    PromptLeakError,
    ProviderError,
)
from dcs_model_gateway.masking import SAMPLES, mask, scan
from dcs_model_gateway.providers.base import Provider
from dcs_model_gateway.registry import Prompt, PromptRegistry, builtin
from dcs_model_gateway.types import Answer, Ask, ModelReply, ModelRequest, Repair

log = logging.getLogger(__name__)


class Policy(Protocol):
    async def llm_mode(self, org_id: uuid.UUID) -> LlmMode:
        """The mode in force for the organisation, with the platform switch applied."""
        ...

    async def budget_left(self, org_id: uuid.UUID) -> int:
        """Millionths of a US dollar the organisation may still spend on models this month (none when <= 0)."""
        ...


class Meter(Protocol):
    async def record(self, call: LlmCall) -> None: ...


class ResponseCache(Protocol):
    """Answers kept per organisation, by :func:`cache_key`, for as long as the panel says."""

    async def get(self, org_id: uuid.UUID, key: str) -> Any | None: ...

    async def put(self, org_id: uuid.UUID, key: str, prompt_version: str, model: str, value: Any) -> None: ...


def cache_key(prompt: Prompt, model: str, system: str, user: str) -> str:
    """What makes two asks the same: the prompt version, the model and the text sent (masked values included)."""
    body = [prompt.id, model, system, user, prompt.max_output_tokens, prompt.temperature]
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ModelGateway:
    def __init__(
        self,
        provider: Provider,
        policy: Policy,
        meter: Meter,
        prompts: PromptRegistry | None = None,
        clock: Callable[[], float] = time.monotonic,
        cache: ResponseCache | None = None,
    ) -> None:
        self.provider = provider
        self._policy = policy
        self._meter = meter
        self._prompts = prompts or builtin()
        self._clock = clock
        self._cache = cache

    async def ask(self, ask: Ask) -> Answer:
        mode = await self._policy.llm_mode(ask.org_id)
        if mode == "off" or (mode == "self_hosted_only" and not self.provider.self_hosted):
            raise LlmNotAllowedError(mode)
        prompt = self._prompts.get(ask.task, ask.version)
        system, user = self._render(ask, prompt)
        key = cache_key(prompt, ask.route.model, system, user)
        if self._cache is not None:
            hit = await self._cache.get(ask.org_id, key)
            if hit is not None and not any(True for _ in prompt.validator.iter_errors(hit)):
                log.info("llm answer from the cache", extra={"task": prompt.id, "model": ask.route.model})
                return Answer(hit, prompt.id, ask.route.model, 0, 0, 0, 0, cached=True)
        if await self._policy.budget_left(ask.org_id) <= 0:
            log.info("llm budget spent", extra={"task": prompt.id})
            raise BudgetSpentError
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
                await self._keep(ask, prompt, key, value)
                return Answer(value, prompt.id, ask.route.model, attempt, tokens_in, tokens_out, cost)
            if attempt == 2:
                raise InvalidAnswerError(problems)
            request = dataclasses.replace(request, repair=Repair(reply, problems))
        raise AssertionError("unreachable")  # pragma: no cover

    async def _keep(self, ask: Ask, prompt: Prompt, key: str, value: Any) -> None:
        """Into the response cache. The answer was paid for and metered, so a cache that cannot write only logs."""
        if self._cache is None:
            return
        try:
            await self._cache.put(ask.org_id, key, prompt.id, ask.route.model, value)
        except Exception as exc:  # noqa: BLE001 - any failure of the store; the caller still gets the answer
            log.warning("llm answer not cached", extra={"task": prompt.id, "error": type(exc).__name__})

    def _render(self, ask: Ask, prompt: Prompt) -> tuple[str, str]:
        """The prompt's text with the masked samples, if it shows any, after the scanner found nothing in it."""
        values = dict(ask.inputs)
        known: tuple[str, ...] = ()
        if SAMPLES in prompt.inputs:
            if SAMPLES in ask.inputs:
                raise PromptError(
                    f"{prompt.id}: sample values go in Ask.samples, where the gateway masks them"
                )
            if ask.samples is None or ask.mask_key is None:
                raise PromptError(
                    f"{prompt.id} shows sample values: give Ask.samples and the tenant's mask key"
                )
            masked = mask(ask.samples, ask.mask_key)
            values[SAMPLES], known = masked.text, masked.known
        elif ask.samples:
            raise PromptError(f"{prompt.id} shows no sample values")
        system, user = prompt.render(values)
        kinds = scan(f"{system}\n{user}", known)
        if kinds:
            log.warning("prompt withheld", extra={"task": prompt.id, "found": list(kinds)})
            raise PromptLeakError(kinds)
        return system, user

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
