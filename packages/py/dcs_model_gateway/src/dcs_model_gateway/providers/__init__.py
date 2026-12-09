"""Provider adapters: Bedrock (default, F2), OpenAI-compatible endpoints (ADR-0056) and the fake (dev and CI)."""

from dcs_model_gateway.providers.base import Provider
from dcs_model_gateway.providers.bedrock import BedrockProvider
from dcs_model_gateway.providers.fake import Cassette, FakeProvider, RecordingProvider
from dcs_model_gateway.providers.openai_compatible import OpenAICompatibleProvider

__all__ = [
    "BedrockProvider",
    "Cassette",
    "FakeProvider",
    "OpenAICompatibleProvider",
    "Provider",
    "RecordingProvider",
]
