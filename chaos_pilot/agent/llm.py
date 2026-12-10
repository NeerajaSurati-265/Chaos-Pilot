"""The Claude client the agent uses, behind a one-method interface so tests can script it.

AnthropicLLM.create(request, timeout) calls messages.create with the exact request the
investigator built. It is created on first use, so wiring needs no API key.
"""
import os
from typing import Any, Protocol

DEFAULT_TIMEOUT_SECONDS = 120.0


class LLMClient(Protocol):
    def create(self, request: dict, timeout: float) -> Any: ...


class AnthropicLLM:
    def __init__(self, client: Any = None, timeout: float | None = None):
        self._client = client
        self.timeout = timeout or float(os.getenv("CHAOS_PILOT_LLM_TIMEOUT",
                                                  DEFAULT_TIMEOUT_SECONDS))

    @property
    def client(self):
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic(timeout=self.timeout, max_retries=1)
        return self._client

    def create(self, request: dict, timeout: float) -> Any:
        return self.client.messages.create(**request, timeout=min(timeout, self.timeout))


def block_to_dict(block: Any) -> dict:
    """A content block as a plain dict (for audit and tests); SDK objects and test fakes."""
    if isinstance(block, dict):
        return block
    dump = getattr(block, "model_dump", None)
    if callable(dump):
        return dump(exclude_none=True)
    return {k: v for k, v in vars(block).items() if v is not None}
