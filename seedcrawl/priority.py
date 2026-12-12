"""Frontier priority scoring and query term expansion."""

import math
import re
from functools import lru_cache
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


class TermExpansionError(ValueError):
    """The model answered but gave no usable terms. `usd` is what that answer cost."""

    def __init__(self, message: str, usd: float):
        super().__init__(message)
        self.usd = usd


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
    raw = result.input.get("terms")
    if not isinstance(raw, list):
        raise TermExpansionError("term expansion returned no usable terms", result.usd)
    cleaned = (term.strip().lower() for term in raw if isinstance(term, str))
    unique = dict.fromkeys(term for term in cleaned if term)
    if not unique:
        raise TermExpansionError("term expansion returned no usable terms", result.usd)
    return TermExpansion(list(unique)[:MAX_TERMS], result.usd)


@lru_cache(maxsize=512)
def _term_pattern(term: str) -> re.Pattern[str]:
    """Match the term when not embedded in a longer word; spaces match any whitespace.

    Lookarounds instead of \\b so terms like "c++" and "c#" still match.
    """
    body = r"\s+".join(re.escape(part) for part in term.split())
    return re.compile(rf"(?<!\w){body}(?!\w)", re.IGNORECASE)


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
        if _term_pattern(term).search(text):
            hits += weight
    return min(1.0, hits / (FULL_SCORE_SHARE * total))


def inlink_score(inlinks_relevant: int) -> float:
    """Diminishing-returns score in [0, 1] that saturates at 7 relevant inlinks."""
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


def expand_priority(peer_score: float, queued: int, is_list: bool) -> float:
    """Score of one more extra page of a domain that already has `queued` URLs.

    Each further page of a known site is less likely to lead anywhere new, so
    the score is divided by the page's position among its domain's URLs (the
    home page is the first). A list domain keeps the full score: its extra
    pages are where new domains are.
    """
    return peer_score if is_list else peer_score / (1 + queued)
