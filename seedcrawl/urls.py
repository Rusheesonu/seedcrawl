from functools import lru_cache
from importlib import resources
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from tldextract import TLDExtract

_DEFAULT_PORTS = {"http": 80, "https": 443}
_TRACKING_PARAMS = {"fbclid", "gclid"}

# An empty suffix_list_urls tuple makes tldextract use its bundled snapshot
# and never fetch the live list.
_extract = TLDExtract(suffix_list_urls=(), cache_dir=None)


def canonical_url(url: str, base: str | None = None) -> str | None:
    try:
        parts = urlsplit(urljoin(base, url) if base else url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in _DEFAULT_PORTS or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS[parts.scheme]:
        host = f"{host}:{port}"
    return urlunsplit((parts.scheme, host, parts.path or "/", _clean_query(parts.query), ""))


def _clean_query(query: str) -> str:
    pairs = [
        (key, value)
        for key, value in parse_qsl(query, keep_blank_values=True)
        if not _is_tracking_param(key)
    ]
    return urlencode(sorted(pairs))


def _is_tracking_param(name: str) -> bool:
    name = name.lower()
    return name.startswith("utm_") or name in _TRACKING_PARAMS


def registrable_domain(url: str) -> str | None:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    if not host:
        return None
    result = _extract(host)
    if not result.suffix or not result.domain:
        return None
    domain = f"{result.domain}.{result.suffix}"
    return domain.removeprefix("www.")


@lru_cache(maxsize=1)
def _blocklist() -> frozenset[str]:
    text = resources.files("seedcrawl").joinpath("blocklist.txt").read_text(encoding="utf-8")
    entries = (line.split("#", 1)[0].strip().lower() for line in text.splitlines())
    return frozenset(entry for entry in entries if entry)


def is_blocked_domain(domain: str) -> bool:
    labels = domain.strip().strip(".").lower().split(".")
    blocklist = _blocklist()
    return any(".".join(labels[i:]) in blocklist for i in range(len(labels)))
