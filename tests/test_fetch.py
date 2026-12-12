import httpx
import pytest

from seedcrawl import netguard
from seedcrawl.fetch import Fetcher
from seedcrawl.netguard import UnsafeHost

PUBLIC_IP = "93.184.216.34"
HTML = {"content-type": "text/html; charset=utf-8"}


@pytest.fixture
def resolve(monkeypatch):
    table = {"example.com": [PUBLIC_IP], "internal.example": ["10.0.0.5"]}
    calls = []

    def fake(host):
        calls.append(host)
        return table[host] if host in table else [host]

    monkeypatch.setattr(netguard, "_resolve", fake)
    fake.table = table
    fake.calls = calls
    return fake


def make_fetcher(handler, clock=None):
    kwargs = {"clock": clock} if clock else {}
    return Fetcher(user_agent="seedcrawl-test", transport=httpx.MockTransport(handler), **kwargs)


async def test_blocks_private_ip(resolve):
    seen = []
    fetcher = make_fetcher(lambda request: seen.append(request) or httpx.Response(200))
    result = await fetcher.fetch("http://internal.example/")
    assert result.blocked_reason == "unsafe_host"
    assert seen == []


async def test_blocks_redirect_to_metadata(resolve):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})

    result = await make_fetcher(handler).fetch("http://example.com/")
    assert result.blocked_reason == "unsafe_host"
    assert seen == [f"http://{PUBLIC_IP}/"]


async def test_connects_to_vetted_address_and_keeps_host(resolve):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, headers=HTML, text="<p>hi</p>")

    result = await make_fetcher(handler).fetch("https://example.com/a?b=1")
    assert result.error is None
    request = seen[0]
    assert request.url.host == PUBLIC_IP
    assert request.headers["host"] == "example.com"
    assert request.extensions["sni_hostname"] == "example.com"
    assert resolve.calls == ["example.com"]


async def test_refuses_unusual_port_and_scheme(resolve):
    fetcher = make_fetcher(lambda request: httpx.Response(200))
    assert (await fetcher.fetch("http://example.com:8080/")).blocked_reason == "unsafe_host"
    assert (await fetcher.fetch("ftp://example.com/")).blocked_reason == "unsafe_host"


async def test_redirects_are_followed_and_capped(resolve):
    def handler(request):
        return httpx.Response(302, headers={"location": "/next"})

    result = await make_fetcher(handler).fetch("http://example.com/")
    assert result.error == "too_many_redirects"


async def test_follows_redirect_to_final_url(resolve):
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(301, headers={"location": "/landing?utm_source=x"})
        return httpx.Response(200, headers=HTML, text="<p>done</p>")

    result = await make_fetcher(handler).fetch("http://example.com/")
    assert result.final_url == "http://example.com/landing"
    assert result.text == "done"


async def test_robots_disallow(resolve):
    def handler(request):
        assert request.url.path == "/robots.txt"
        return httpx.Response(200, text="User-agent: *\nDisallow: /\n")

    assert await make_fetcher(handler).allowed("http://example.com/page") is False


async def test_robots_missing_allows_and_server_error_disallows(resolve):
    status = {"code": 404}
    fetcher = make_fetcher(lambda request: httpx.Response(status["code"]))
    assert await fetcher.allowed("http://example.com/a") is True
    status["code"] = 503
    assert await make_fetcher(lambda request: httpx.Response(503)).allowed("http://example.com/a") is False


async def test_robots_cached_for_an_hour(resolve):
    now = {"t": 0.0}
    hits = []

    def handler(request):
        hits.append(request)
        return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")

    fetcher = make_fetcher(handler, clock=lambda: now["t"])
    assert await fetcher.allowed("http://example.com/public") is True
    assert await fetcher.allowed("http://example.com/private/x") is False
    assert len(hits) == 1
    now["t"] = 3601
    await fetcher.allowed("http://example.com/public")
    assert len(hits) == 2


async def test_robots_on_unsafe_host_is_disallowed(resolve):
    fetcher = make_fetcher(lambda request: httpx.Response(200))
    assert await fetcher.allowed("http://internal.example/") is False


async def test_size_cap(resolve):
    body = b"<p>" + b"a" * 5_000_000 + b"</p>"
    result = await make_fetcher(lambda r: httpx.Response(200, headers=HTML, content=body)).fetch(
        "http://example.com/"
    )
    assert result.error is None
    assert len(result.html) <= 2_000_000


async def test_non_html(resolve):
    handler = lambda r: httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF")
    result = await make_fetcher(handler).fetch("http://example.com/x.pdf")
    assert result.error == "non_html"
    assert result.text == ""
    assert result.html is None


async def test_text_strips_scripts(resolve):
    page = (
        "<html><head><style>p{}</style></head><body><nav>menu</nav>"
        "<script>var x=1;</script><p>Hello   \n world</p><noscript>nope</noscript>"
        "<footer>foot</footer></body></html>"
    )
    result = await make_fetcher(lambda r: httpx.Response(200, headers=HTML, text=page)).fetch(
        "http://example.com/"
    )
    assert result.text == "Hello world"
    assert "<script>" in result.html


async def test_declared_charset_is_used(resolve):
    handler = lambda r: httpx.Response(
        200, headers={"content-type": "text/html; charset=latin-1"}, content="<p>caf\xe9</p>".encode("latin-1")
    )
    result = await make_fetcher(handler).fetch("http://example.com/")
    assert result.text == "caf\xe9"


@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.1", "127.0.0.1", "169.254.169.254", "224.0.0.1", "240.0.0.1", "0.0.0.0",
        "192.168.1.1", "100.64.0.1", "::1", "fe80::1", "fc00::1", "ff02::1", "::",
        "::ffff:10.0.0.1", "64:ff9b::a00:1", "2002:0a00:0001::", "2001:0:4136:e378:8000:63bf:f5ff:fffe",
    ],
)
def test_unsafe_addresses_rejected(monkeypatch, address):
    monkeypatch.setattr(netguard, "_resolve", lambda host: [address])
    with pytest.raises(UnsafeHost):
        netguard.check_host("anything.example")


def test_one_unsafe_address_among_many_rejects(monkeypatch):
    monkeypatch.setattr(netguard, "_resolve", lambda host: [PUBLIC_IP, "10.0.0.5"])
    with pytest.raises(UnsafeHost):
        netguard.check_host("mixed.example")


def test_public_addresses_pass(monkeypatch):
    monkeypatch.setattr(netguard, "_resolve", lambda host: [PUBLIC_IP, "2606:2800:220:1::1"])
    assert netguard.check_host("example.com") is None
