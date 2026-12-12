import asyncio
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urljoin
from urllib.robotparser import RobotFileParser

import httpx
from selectolax.lexbor import LexborHTMLParser

from seedcrawl.netguard import DnsFailure, PinnedTransport, UnsafeHost
from seedcrawl.urls import canonical_url

TIMEOUT_SECONDS = 10.0
MAX_REDIRECTS = 5
MAX_BODY_BYTES = 2_000_000
ROBOTS_TTL_SECONDS = 3600
HTML_TYPES = {"text/html", "application/xhtml+xml"}
STRIPPED_TAGS = ["script", "style", "nav", "footer", "noscript"]
REDIRECT_STATUSES = {301, 302, 303, 307, 308}


@dataclass
class FetchResult:
    url: str
    final_url: str
    status: int
    html: str | None
    text: str
    error: str | None
    blocked_reason: str | None


@dataclass
class _Response:
    final_url: str
    status: int
    headers: httpx.Headers
    body: bytes
    charset: str | None


class _TooManyRedirects(Exception):
    pass


class _BadRedirect(Exception):
    pass


_BAD_URL = (UnicodeError, ValueError, httpx.InvalidURL)


class Fetcher:
    def __init__(
        self,
        user_agent: str,
        transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        factory = transport_factory or (lambda: httpx.AsyncHTTPTransport(http2=True))
        self._client = httpx.AsyncClient(
            transport=PinnedTransport(factory),
            headers={"user-agent": user_agent},
            timeout=TIMEOUT_SECONDS,
            follow_redirects=False,
        )
        self._user_agent = user_agent
        self._clock = clock
        self._robots: dict[str, tuple[float, RobotFileParser | bool]] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch(self, url: str) -> FetchResult:
        failure = _failure_factory(url)
        try:
            response = await self._get(url)
        except UnsafeHost:
            return failure(blocked_reason="unsafe_host")
        except DnsFailure:
            return failure(error="dns_failed")
        except _TooManyRedirects:
            return failure(error="too_many_redirects")
        except _BadRedirect:
            return failure(error="bad_redirect")
        except (TimeoutError, httpx.TimeoutException):
            return failure(error="timeout")
        except _BAD_URL:
            return failure(error="invalid_url")
        except httpx.HTTPError:
            return failure(error="request_failed")
        return _to_result(url, response)

    async def allowed(self, url: str) -> bool:
        canonical = canonical_url(url)
        if canonical is None:
            return False
        scheme, _, rest = canonical.partition("://")
        origin = f"{scheme}://{rest.split('/', 1)[0]}"
        rules = await self._robots_for(origin)
        if isinstance(rules, bool):
            return rules
        return rules.can_fetch(self._user_agent, canonical)

    async def _robots_for(self, origin: str) -> RobotFileParser | bool:
        cached = self._robots.get(origin)
        if cached and self._clock() - cached[0] < ROBOTS_TTL_SECONDS:
            return cached[1]
        rules = await self._load_robots(origin)
        self._robots[origin] = (self._clock(), rules)
        return rules

    async def _load_robots(self, origin: str) -> RobotFileParser | bool:
        try:
            response = await self._get(f"{origin}/robots.txt")
        except (UnsafeHost, DnsFailure, _TooManyRedirects, _BadRedirect, TimeoutError, httpx.HTTPError, *_BAD_URL):
            return False
        if response.status >= 500:
            return False
        if response.status >= 400:
            return True
        parser = RobotFileParser()
        parser.parse(_decode(response).splitlines())
        return parser

    async def _get(self, url: str) -> _Response:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            return await self._follow(url)

    async def _follow(self, url: str) -> _Response:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            async with self._client.stream("GET", current) as response:
                if response.status_code not in REDIRECT_STATUSES:
                    return await _read(canonical_url(current) or current, response)
                target = response.headers.get("location")
            if not target:
                raise _BadRedirect(target)
            current = urljoin(current, target)
        raise _TooManyRedirects(url)


async def _read(url: str, response: httpx.Response) -> _Response:
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        chunks.append(chunk[: MAX_BODY_BYTES - size])
        size += len(chunks[-1])
        if size >= MAX_BODY_BYTES:
            break
    return _Response(url, response.status_code, response.headers, b"".join(chunks), response.charset_encoding)


def _decode(response: _Response) -> str:
    try:
        return response.body.decode(response.charset or "utf-8", errors="replace")
    except LookupError:
        return response.body.decode("utf-8", errors="replace")


def _is_html(headers: httpx.Headers) -> bool:
    media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return media_type in HTML_TYPES


def _to_result(url: str, response: _Response) -> FetchResult:
    if not _is_html(response.headers):
        return FetchResult(url, response.final_url, response.status, None, "", "non_html", None)
    html = _decode(response)
    return FetchResult(url, response.final_url, response.status, html, extract_text(html), None, None)


def extract_text(html: str) -> str:
    tree = LexborHTMLParser(html)
    tree.strip_tags(STRIPPED_TAGS)
    root = tree.body or tree.root
    if root is None:
        return ""
    return re.sub(r"\s+", " ", root.text(separator=" ")).strip()


def _failure_factory(url: str) -> Callable[..., FetchResult]:
    def failure(error: str | None = None, blocked_reason: str | None = None) -> FetchResult:
        return FetchResult(url, url, 0, None, "", error, blocked_reason)

    return failure
