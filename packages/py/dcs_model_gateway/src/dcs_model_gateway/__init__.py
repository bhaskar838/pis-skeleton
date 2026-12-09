"""The Model Gateway (plan D3, ADR-0048): providers, versioned prompts, checked answers and metering.

Used only by the mapping worker. The transform and data paths may not import it (D4, ADR-0044), and neither may any
other service (import-linter contracts in ``pyproject.toml``).
"""

from dcs_model_gateway.errors import (
    BudgetSpentError,
    GatewayError,
    InvalidAnswerError,
    LlmNotAllowedError,
    ModelRefusedError,
    PromptError,
    PromptLeakError,
    ProviderError,
    ProviderFailedError,
    ProviderUnavailableError,
)
from dcs_model_gateway.gateway import Meter, ModelGateway, Policy, ResponseCache, cache_key
from dcs_model_gateway.registry import Prompt, PromptRegistry, builtin
from dcs_model_gateway.types import Answer, Ask, ModelReply, ModelRequest, Price, Route, Samples

__all__ = [
    "Answer",
    "Ask",
    "BudgetSpentError",
    "GatewayError",
    "InvalidAnswerError",
    "LlmNotAllowedError",
    "Meter",
    "ModelGateway",
    "ModelRefusedError",
    "ModelReply",
    "ModelRequest",
    "Policy",
    "Price",
    "Prompt",
    "PromptError",
    "PromptLeakError",
    "PromptRegistry",
    "ProviderError",
    "ProviderFailedError",
    "ProviderUnavailableError",
    "ResponseCache",
    "Route",
    "Samples",
    "builtin",
    "cache_key",
]
