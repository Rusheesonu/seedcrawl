import pytest

from seedcrawl.urls import canonical_url, is_blocked_domain, registrable_domain


def test_canonical_url_normalises_scheme_host_port_fragment_and_query():
    url = "HTTPS://WWW.Example.com:443/a?utm_source=x&b=2&a=1#top"
    assert canonical_url(url) == "https://www.example.com/a?a=1&b=2"


def test_canonical_url_keeps_non_default_port():
    assert canonical_url("http://example.com:8080/a") == "http://example.com:8080/a"


def test_canonical_url_drops_default_http_port():
    assert canonical_url("http://example.com:80/a") == "http://example.com/a"


def test_canonical_url_drops_tracking_params_only():
    url = "https://example.com/p?fbclid=1&gclid=2&utm_medium=m&UTM_Campaign=c&id=7"
    assert canonical_url(url) == "https://example.com/p?id=7"


def test_canonical_url_drops_empty_query_after_stripping():
    assert canonical_url("https://example.com/p?utm_source=x") == "https://example.com/p"


def test_canonical_url_gives_bare_host_a_root_path():
    assert canonical_url("https://Example.com") == "https://example.com/"


def test_canonical_url_resolves_relative_against_base():
    assert canonical_url("/x", base="https://a.com/y/") == "https://a.com/x"
    assert canonical_url("z?b=1", base="https://a.com/y/") == "https://a.com/y/z?b=1"


@pytest.mark.parametrize(
    "url",
    [
        "mailto:a@b.com",
        "javascript:void(0)",
        "tel:+15551234",
        "ftp://example.com/file",
        "data:text/plain,hi",
        "",
        "/relative/without/base",
        "http://",
        "http://example.com:notaport/",
    ],
)
def test_canonical_url_rejects_non_http_and_malformed(url):
    assert canonical_url(url) is None


def test_registrable_domain_handles_multi_part_suffix():
    assert registrable_domain("https://shop.bbc.co.uk/x") == "bbc.co.uk"


def test_registrable_domain_strips_www():
    assert registrable_domain("https://www.example.com") == "example.com"


@pytest.mark.parametrize(
    "url",
    ["http://localhost/", "http://127.0.0.1/", "http://[::1]/", "http://intranet/", "not a url"],
)
def test_registrable_domain_none_without_registrable_suffix(url):
    assert registrable_domain(url) is None


def test_registrable_domain_does_not_use_network(monkeypatch):
    import socket

    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    assert registrable_domain("https://a.b.example.org.uk/") == "example.org.uk"


@pytest.mark.parametrize("domain", ["facebook.com", "l.facebook.com", "WWW.Facebook.com", "youtu.be"])
def test_is_blocked_domain_matches_exact_and_subdomains(domain):
    assert is_blocked_domain(domain)


@pytest.mark.parametrize("domain", ["bluebottlecoffee.com", "notfacebook.com", "facebook.com.evil.org", ""])
def test_is_blocked_domain_does_not_match_lookalikes(domain):
    assert not is_blocked_domain(domain)


def test_is_blocked_domain_keeps_hosted_sites_crawlable():
    assert not is_blocked_domain("someshop.github.io")
    assert not is_blocked_domain("someblog.blogspot.com")


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://someshop.github.io/a", "someshop.github.io"),
        ("https://a.blogspot.com/", "a.blogspot.com"),
        ("https://roaster.myshopify.com/", "roaster.myshopify.com"),
    ],
)
def test_registrable_domain_separates_sites_on_shared_platforms(url, expected):
    assert registrable_domain(url) == expected


def test_registrable_domain_none_for_bare_suffix():
    assert registrable_domain("https://co.uk/") is None
    assert registrable_domain("https://www.co.uk/") != "co.uk"


def test_trailing_dot_host_is_equivalent():
    assert canonical_url("https://example.com./a") == "https://example.com/a"
    assert registrable_domain("https://shop.example.com./") == "example.com"
    assert is_blocked_domain("facebook.com.")


def test_idn_hosts_become_punycode():
    assert canonical_url("https://münchen.de/a") == "https://xn--mnchen-3ya.de/a"
    assert canonical_url("https://xn--mnchen-3ya.de/a") == "https://xn--mnchen-3ya.de/a"
    assert registrable_domain("https://www.münchen.de/") == "xn--mnchen-3ya.de"
    assert registrable_domain("https://www.xn--mnchen-3ya.de/") == "xn--mnchen-3ya.de"


def test_is_blocked_domain_sees_punycode_form(monkeypatch):
    monkeypatch.setattr("seedcrawl.urls._blocklist", lambda: frozenset({"xn--mnchen-3ya.de"}))
    assert is_blocked_domain("münchen.de")


def test_canonical_url_keeps_percent_encoding_as_given():
    assert canonical_url("https://example.com/a%20b?q=%C3%A9") == "https://example.com/a%20b?q=%C3%A9"
