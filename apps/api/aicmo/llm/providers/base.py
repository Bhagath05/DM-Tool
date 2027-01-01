from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True, slots=True)
class LLMMessage:
    role: str  # "system" | "user" | "assistant"
    content: str


@dataclass(frozen=True, slots=True)
class LLMUsage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class LLMResult[ResultT: BaseModel]:
    data: ResultT
    model: str
    usage: LLMUsage
    # P0-4F.17D: the provider's response identifier (e.g. OpenAI/Anthropic
    # `resp.id`), for the durable provider-operation ledger + reconciliation.
    # None when the provider/endpoint supplies none (e.g. gpt-image-1, Ollama).
    # NEVER the response body — an id only.
    provider_reference: str | None = None


class LLMProvider(Protocol):
    name: str

    async def generate_structured(
        self,
        *,
        model: str,
        system: str | None,
        messages: list[LLMMessage],
        response_schema: type[T],
        temperature: float = 0.7,
        max_tokens: int = 2048,
    ) -> LLMResult[T]:
        """Run a chat completion and return an instance of `response_schema`."""
        ...
