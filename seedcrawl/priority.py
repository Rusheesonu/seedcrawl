"""Frontier priority scoring and query term expansion."""

import math
import re
from dataclasses import dataclass

from seedcrawl.config import MAX_HOPS, W_ANCHOR, W_HOPS, W_INLINK, W_PARENT
from seedcrawl.llm import ToolCaller

MAX_TERMS = 40
PHRASE_WEIGHT = 2
# Share of the weighted terms that must appear for a full score.
FULL_SCORE_SHARE = 0.25

_EXPAND_SYSTEM = "You help a web crawler recognise relevant pages."
_EXPAND_TOOL = {
    "name": "report_terms",
    "description": "Report the search terms.",
    "input_schema": {
        "type": "object",
        "properties": {"terms": {"type": "array", "items": {"type": "string"}}},
        "required": ["terms"],
    },
}


@dataclass(frozen=True)
class TermExpansion:
    terms: list[str]
    usd: float


async def expand_terms(looking_for: str, client: ToolCaller) -> TermExpansion:
    """Ask the model for words and short phrases a relevant page would contain."""
    prompt = (
        f"I am looking for: {looking_for}\n"
        "List 20 to 40 lowercase words and short phrases that a page about "
        "this would likely contain."
    )
    result = await client.tool_call(
        system=_EXPAND_SYSTEM, prompt=prompt, tool=_EXPAND_TOOL, max_tokens=600
    )
    raw = result.input.get("terms", [])
    cleaned = (term.strip().lower() for term in raw if isinstance(term, str))
    unique = dict.fromkeys(term for term in cleaned if term)
    return TermExpansion(list(unique)[:MAX_TERMS], result.usd)


def text_match(terms: list[str], text: str) -> float:
    """Score in [0, 1] for how many terms appear in `text` as whole words.

    A term containing a space is a phrase and weighs double. The score reaches
    1.0 when a quarter of the total weight is present.
    """
    if not terms or not text:
        return 0.0
    total = hits = 0
    for term in terms:
        weight = PHRASE_WEIGHT if " " in term else 1
        total += weight
        if re.search(rf"\b{re.escape(term)}\b", text, re.IGNORECASE):
            hits += weight
    return min(1.0, hits / (FULL_SCORE_SHARE * total))


def inlink_score(inlinks_relevant: int) -> float:
    return min(1.0, math.log2(1 + inlinks_relevant) / 3)


def priority(
    anchor_ctx_match: float,
    parent_conf: float,
    inlinks_relevant: int,
    hops: int,
    max_hops: int = MAX_HOPS,
) -> float:
    return (
        W_ANCHOR * anchor_ctx_match
        + W_PARENT * parent_conf
        + W_INLINK * inlink_score(inlinks_relevant)
        - W_HOPS * (hops / max_hops)
    )
