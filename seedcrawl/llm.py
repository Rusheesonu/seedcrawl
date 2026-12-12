"""Interface the rest of seedcrawl uses to call the judge model."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ToolResult:
    input: dict
    usd: float


class ToolCaller(Protocol):
    async def tool_call(
        self, *, system: str, prompt: str, tool: dict, max_tokens: int
    ) -> ToolResult: ...
