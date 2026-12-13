import asyncio
import ipaddress
import socket
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import httpx

ALLOWED_PORTS = {"http": 80, "https": 443}
MAX_HOST_TRANSPORTS = 256

_NAT64 = ipaddress.ip_network("64:ff9b::/96")

# getaddrinfo cannot be cancelled: a lookup that hangs keeps its thread until
# the resolver gives up, even after the caller's timeout. Lookups get their own
# threads, so hung ones can only delay other lookups, never the database calls
# and lease renewals on the loop's default executor.
DNS_THREADS = 8
_dns_threads = ThreadPoolExecutor(max_workers=DNS_THREADS, thread_name_prefix="seedcrawl-dns")


class UnsafeHost(Exception):
    pass


class DnsFailure(Exception):
    pass


def _resolve(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise DnsFailure(f"cannot resolve {host}") from exc
    return list(dict.fromkeys(info[4][0] for info in infos))


def _embedded_ipv4(address: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if address.ipv4_mapped:
        return address.ipv4_mapped
    if address in _NAT64:
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    if address.sixtofour:
        return address.sixtofour
    if address.teredo:
        return address.teredo[1]
    return None


def _is_safe(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        embedded = _embedded_ipv4(address)
        if embedded is not None and not _is_safe(embedded):
            return False
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ) and address.is_global


def vetted_addresses(host: str) -> list[str]:
    """Resolve host once and return its addresses, or raise if any is unsafe."""
    addresses = _resolve(host.strip("[]"))
    if not addresses:
        raise DnsFailure(f"{host} has no addresses")
    for text in addresses:
        try:
            address = ipaddress.ip_address(text.split("%")[0])
        except ValueError as exc:
            raise UnsafeHost(f"{host} resolved to {text}") from exc
        if not _is_safe(address):
            raise UnsafeHost(f"{host} resolves to non-public address {text}")
    return addresses


async def vet(host: str) -> list[str]:
    """`vetted_addresses` on the DNS threads."""
    return await asyncio.get_running_loop().run_in_executor(_dns_threads, vetted_addresses, host)


class PinnedTransport(httpx.AsyncBaseTransport):
    """Vets the destination of every request and connects to the vetted address.

    The hostname is resolved exactly once per request. The request is rewritten
    to target a vetted IP while the Host header and the TLS server name keep the
    original hostname, so certificates are still verified against it and a later
    DNS answer cannot redirect the connection.

    Connection pools are keyed by (scheme, hostname, port), one inner transport
    each, so two hostnames sharing an IP never share a TLS connection.
    """

    def __init__(self, transport_factory: Callable[[], httpx.AsyncBaseTransport]):
        self._factory = transport_factory
        self._transports: OrderedDict[tuple[str, str, int | None], httpx.AsyncBaseTransport] = (
            OrderedDict()
        )

    async def _transport_for(self, url: httpx.URL) -> httpx.AsyncBaseTransport:
        key = (url.scheme, url.host, url.port)
        if key in self._transports:
            self._transports.move_to_end(key)
            return self._transports[key]
        transport = self._factory()
        self._transports[key] = transport
        if len(self._transports) > MAX_HOST_TRANSPORTS:
            _, oldest = self._transports.popitem(last=False)
            await oldest.aclose()
        return transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme not in ALLOWED_PORTS:
            raise UnsafeHost(f"scheme {url.scheme} is not allowed")
        if url.port not in (None, ALLOWED_PORTS[url.scheme]):
            raise UnsafeHost(f"port {url.port} is not allowed")
        addresses = await vet(url.host)
        inner = await self._transport_for(url)
        last_error: httpx.ConnectError | httpx.ConnectTimeout | None = None
        for address in addresses:
            try:
                return await inner.handle_async_request(_pin(request, address))
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_error = exc
        raise last_error

    async def aclose(self) -> None:
        transports, self._transports = list(self._transports.values()), OrderedDict()
        for transport in transports:
            await transport.aclose()


def _pin(request: httpx.Request, address: str) -> httpx.Request:
    return httpx.Request(
        request.method,
        request.url.copy_with(host=address),
        headers=request.headers,
        stream=request.stream,
        extensions={**request.extensions, "sni_hostname": request.url.host},
    )
