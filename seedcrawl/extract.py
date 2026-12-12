import hashlib
import re
from dataclasses import dataclass

from selectolax.lexbor import LexborHTMLParser, LexborNode

from seedcrawl.urls import canonical_url, is_blocked_domain, registrable_domain

CONTEXT_CHARS = 200
BLOCK_TAGS = {"li", "p", "td", "div"}
PEER_KEYWORDS = re.compile(
    r"links|partners|friends|stockists|retailers|members|directory|resources"
    r"|wholesale|where-to-buy|lineup|artists|community",
    re.IGNORECASE,
)
PATH_WEIGHT = 2
SIMHASH_BITS = 64
SHINGLE_SIZE = 3
NEAR_DUPLICATE_DISTANCE = 3


@dataclass
class OutLink:
    url: str
    domain: str
    anchor: str
    context: str


def external_links(html: str, page_url: str) -> list[OutLink]:
    """Links to other registrable domains, one per domain with the longest anchor plus context."""
    own_domain = registrable_domain(page_url)
    best: dict[str, OutLink] = {}
    for node, url in _resolved_anchors(html, page_url):
        domain = registrable_domain(url)
        if domain is None or domain == own_domain or is_blocked_domain(domain):
            continue
        anchor = _anchor_text(node)
        link = OutLink(url, domain, anchor, _context(node, anchor))
        current = best.get(domain)
        if current is None or _evidence_size(link) > _evidence_size(current):
            best[domain] = link
    return [link for link in best.values() if link.anchor]


def peer_pages(html: str, page_url: str, limit: int = 4) -> list[str]:
    """Same-site pages worth expanding, best keyword match first (path outweighs anchor)."""
    own_domain = registrable_domain(page_url)
    own_url = canonical_url(page_url)
    scores: dict[str, int] = {}
    for node, url in _resolved_anchors(html, page_url):
        if registrable_domain(url) != own_domain or url == own_url or url in scores:
            continue
        path = url.split("://", 1)[-1].partition("/")[2]
        score = PATH_WEIGHT * _keyword_hits(path) + _keyword_hits(_anchor_text(node))
        if score:
            scores[url] = score
    ranked = sorted(scores, key=lambda url: -scores[url])
    return ranked[:limit]


def simhash(text: str) -> int:
    """64-bit simhash over word 3-shingles, stable across processes."""
    words = re.findall(r"\w+", text.lower())
    if len(words) < SHINGLE_SIZE:
        shingles = [" ".join(words)]
    else:
        shingles = [" ".join(words[i : i + SHINGLE_SIZE]) for i in range(len(words) - SHINGLE_SIZE + 1)]
    votes = [0] * SIMHASH_BITS
    for shingle in shingles:
        digest = int.from_bytes(hashlib.blake2b(shingle.encode(), digest_size=8).digest(), "big")
        for bit in range(SIMHASH_BITS):
            votes[bit] += 1 if digest >> bit & 1 else -1
    return sum(1 << bit for bit, vote in enumerate(votes) if vote > 0)


def near_duplicate(a: int, b: int) -> bool:
    return (a ^ b).bit_count() <= NEAR_DUPLICATE_DISTANCE


def _resolved_anchors(html: str, page_url: str):
    for node in LexborHTMLParser(html).css("a[href]"):
        url = canonical_url(node.attributes.get("href") or "", base=page_url)
        if url is not None:
            yield node, url


def _keyword_hits(text: str) -> int:
    return len(set(match.lower() for match in PEER_KEYWORDS.findall(text)))


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _anchor_text(node: LexborNode) -> str:
    attributes = node.attributes
    return _collapse(node.text(separator=" ")) or _collapse(
        attributes.get("aria-label") or attributes.get("title") or ""
    )


def _evidence_size(link: OutLink) -> int:
    return len(link.anchor) + len(link.context)


def _context(node: LexborNode, anchor: str) -> str:
    """Text of the nearest li, p, td or div ancestor, cut to 200 chars centred on the anchor."""
    block = node.parent
    while block is not None and block.tag not in BLOCK_TAGS:
        block = block.parent
    text = _collapse(block.text(separator=" ")) if block is not None else anchor
    if len(text) <= CONTEXT_CHARS:
        return text
    centre = max(text.find(anchor), 0) + len(anchor) // 2
    start = min(max(centre - CONTEXT_CHARS // 2, 0), len(text) - CONTEXT_CHARS)
    return text[start : start + CONTEXT_CHARS].strip()
