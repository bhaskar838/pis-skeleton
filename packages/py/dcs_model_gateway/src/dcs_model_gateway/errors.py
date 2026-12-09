"""What can go wrong on the way to a model, and what the caller does about it (ADR-0048).

| Error | Retry? | The caller |
|---|---|---|
| :class:`LlmNotAllowedError` | no | uses templates and rules only (LLM processing is off for the tenant or platform) |
| :class:`ModelRefusedError` | no | sends the dataset to human review |
| :class:`InvalidAnswerError` | no | sends the dataset to human review (the repair turn did not help either) |
| :class:`ProviderUnavailableError` | yes | lets the workflow retry later (throttling, timeouts, outages) |
| :class:`ProviderFailedError` | no | reports a configuration problem (access, unknown model, a route out of region) |
| :class:`PromptError` | no | has a bug: an unknown task or the wrong inputs |
| :class:`BudgetSpentError` | no | sends the dataset to human review: the organisation's monthly budget is spent |
| :class:`PromptLeakError` | no | uses templates and rules only (the prompt would carry personal data, D6) |

Messages never carry prompt or answer text.
"""

from __future__ import annotations

from dcs_contracts.llm import LlmMode


class GatewayError(Exception):
    """Base class of every gateway error."""


class LlmNotAllowedError(GatewayError):
    def __init__(self, mode: LlmMode) -> None:
        super().__init__(f"LLM processing is {mode!r} for this organisation; no model is called")
        self.mode = mode


class BudgetSpentError(GatewayError):
    def __init__(self) -> None:
        super().__init__("the organisation's monthly LLM budget is spent; no model is called")


class PromptError(GatewayError):
    """A prompt file that does not load, an unknown task or version, or inputs that do not fit the prompt."""


class PromptLeakError(GatewayError):
    """The scanner found personal data in the rendered prompt (``masking.scan``); nothing was sent."""

    def __init__(self, kinds: tuple[str, ...]) -> None:
        super().__init__(f"the prompt would carry personal data ({', '.join(kinds)}); no model is called")
        self.kinds = kinds


class ProviderError(GatewayError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class ProviderUnavailableError(ProviderError):
    """The provider could not answer now; the same request may succeed later."""


class ProviderFailedError(ProviderError):
    """The provider refused the request itself; repeating it will not help."""


class ModelRefusedError(GatewayError):
    def __init__(self) -> None:
        super().__init__("the model or its provider declined to answer")


class InvalidAnswerError(GatewayError):
    def __init__(self, problems: tuple[str, ...]) -> None:
        super().__init__(
            f"the answer did not fit the task's schema after one repair ({len(problems)} problems)"
        )
        self.problems = problems
