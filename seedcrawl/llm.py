"""Interface the rest of seedcrawl uses to call the judge model, and its Anthropic client."""

from dataclasses import dataclass
from typing import Protocol

import anthropic
from pydantic import SecretStr

from seedcrawl.config import (
    HAIKU_CACHE_READ_USD_PER_MTOK,
    HAIKU_CACHE_WRITE_5M_USD_PER_MTOK,
    HAIKU_INPUT_USD_PER_MTOK,
    HAIKU_OUTPUT_USD_PER_MTOK,
    JUDGE_MODEL,
)

MAX_RETRIES = 3
REQUEST_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class ToolResult:
    input: dict
    usd: float


class ToolCaller(Protocol):
    async def tool_call(
        self, *, system: str, prompt: str, tool: dict, max_tokens: int
    ) -> ToolResult: ...


class JudgeCallError(Exception):
    """The model call failed after retries, or did not return the forced tool call.

    `usd` is what the call cost anyway: zero when no response came back, the
    response's price when it lacked the tool call.
    """

    def __init__(self, message: str, usd: float = 0.0):
        super().__init__(message)
        self.usd = usd


def usage_usd(usage) -> float:
    """Dollar cost of one response, from its token usage and the Haiku prices in config."""

    def tokens(name: str) -> int:
        return getattr(usage, name, None) or 0

    per_mtok = (
        tokens("input_tokens") * HAIKU_INPUT_USD_PER_MTOK
        + tokens("output_tokens") * HAIKU_OUTPUT_USD_PER_MTOK
        + tokens("cache_creation_input_tokens") * HAIKU_CACHE_WRITE_5M_USD_PER_MTOK
        + tokens("cache_read_input_tokens") * HAIKU_CACHE_READ_USD_PER_MTOK
    )
    return per_mtok / 1_000_000


class Client:
    """Forced-tool-call wrapper over the Anthropic SDK. The SDK does the retrying."""

    def __init__(self, api_key: str | SecretStr, sdk_client: anthropic.AsyncAnthropic | None = None):
        if isinstance(api_key, SecretStr):
            api_key = api_key.get_secret_value()
        self._sdk = sdk_client or anthropic.AsyncAnthropic(
            api_key=api_key, max_retries=MAX_RETRIES, timeout=REQUEST_TIMEOUT_SECONDS
        )

    async def tool_call(self, *, system: str, prompt: str, tool: dict, max_tokens: int) -> ToolResult:
        try:
            response = await self._sdk.messages.create(
                model=JUDGE_MODEL,
                max_tokens=max_tokens,
                # The system prefix is below the model's minimum cacheable length, so this is a
                # no-op today. It stays so a longer prompt caches without a code change.
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                tools=[tool],
                tool_choice={"type": "tool", "name": tool["name"]},
                thinking={"type": "disabled"},
                messages=[{"role": "user", "content": prompt}],
            )
        except anthropic.APIError as exc:
            raise JudgeCallError(f"{type(exc).__name__}: {exc}") from exc
        for block in response.content:
            if block.type == "tool_use":
                return ToolResult(dict(block.input), usage_usd(response.usage))
        raise JudgeCallError(
            f"no tool_use block in response for tool {tool['name']}", usd=usage_usd(response.usage)
        )

    async def aclose(self) -> None:
        await self._sdk.close()
