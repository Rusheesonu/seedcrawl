from functools import lru_cache
from importlib import resources
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from tldextract import TLDExtract

_DEFAULT_PORTS = {"http": 80, "https": 443}
_TRACKING_PARAMS = {"fbclid", "gclid"}

# An empty suffix_list_urls tuple makes tldextract use its bundled snapshot
# and never fetch the live list. Private suffixes keep sites hosted on shared
# platforms (someshop.github.io) distinct from each other.
_extract = TLDExtract(suffix_list_urls=(), cache_dir=None, include_psl_private_domains=True)


def canonical_url(url: str, base: str | None = None) -> str | None:
    try:
        parts = urlsplit(urljoin(base, url) if base else url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in _DEFAULT_PORTS or not host:
        return None
    host = _normalise_host(host)
    if host is None:
        return None
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS[parts.scheme]:
        host = f"{host}:{port}"
    return urlunsplit((parts.scheme, host, parts.path or "/", _clean_query(parts.query), ""))


def _normalise_host(host: str) -> str | None:
    host = host.rstrip(".")
    if not host:
        return None
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return None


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
    host = _normalise_host(host) if host else None
    if host is None:
        return None
    result = _extract(host)
    if not result.suffix or not result.domain:
        return None
    return f"{result.domain}.{result.suffix}"


@lru_cache(maxsize=1)
def _blocklist() -> frozenset[str]:
    text = resources.files("seedcrawl").joinpath("blocklist.txt").read_text(encoding="utf-8")
    entries = (line.split("#", 1)[0].strip().lower() for line in text.splitlines())
    return frozenset(entry for entry in entries if entry)


def is_blocked_domain(domain: str) -> bool:
    host = _normalise_host(domain.strip().lower())
    if host is None:
        return False
    labels = host.split(".")
    blocklist = _blocklist()
    return any(".".join(labels[i:]) in blocklist for i in range(len(labels)))
