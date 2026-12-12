from pathlib import Path

from seedcrawl.extract import external_links, near_duplicate, peer_pages, simhash
from seedcrawl.fetch import extract_text

FIXTURES = Path(__file__).parent / "fixtures"
STOCKISTS_URL = "https://emberlanecoffee-nz.com/pages/stockists"
HOME_URL = "https://emberlanecoffee-nz.com/"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_external_links_returns_cafe_domains_only():
    links = external_links(fixture("roaster_stockists.html"), STOCKISTS_URL)
    assert [link.domain for link in links] == [
        "harbourbeancafe-nz.com",
        "tidepoolespresso-nz.com",
        "quietcornerroasters-nz.com",
        "northpierbakehouse-nz.com",
        "lanternhillcoffee-nz.com",
        "saltmarshcafe-nz.com",
    ]
    assert all(link.anchor for link in links)


def test_external_links_canonicalise_urls():
    links = external_links(fixture("roaster_stockists.html"), STOCKISTS_URL)
    assert links[0].url == "https://www.harbourbeancafe-nz.com/"


def test_one_link_per_domain_keeps_longest_evidence():
    links = external_links(fixture("roaster_stockists.html"), STOCKISTS_URL)
    quiet = next(link for link in links if link.domain == "quietcornerroasters-nz.com")
    assert quiet.anchor == "Quiet Corner Roasters, about us"
    assert "decaf" in quiet.context


def test_context_comes_from_the_enclosing_block():
    links = external_links(fixture("roaster_stockists.html"), STOCKISTS_URL)
    tidepool = next(link for link in links if link.domain == "tidepoolespresso-nz.com")
    assert tidepool.context == "Tidepool Espresso serves our Kenya filter roast daily."


def test_context_is_capped_at_200_chars_and_centred_on_anchor():
    filler = "word " * 100
    html = f'<p>{filler}<a href="https://far-nz.com/">target link</a> {filler}</p>'
    (link,) = external_links(html, "https://here-nz.com/")
    assert len(link.context) <= 200
    assert "target link" in link.context


def test_external_links_skip_same_domain_and_non_http():
    html = (
        '<a href="/pages/contact">in</a>'
        '<a href="mailto:a@b-nz.com">mail</a>'
        '<a href="javascript:void(0)">js</a>'
        '<a href="https://shop.emberlanecoffee-nz.com/x">sub</a>'
    )
    assert external_links(html, HOME_URL) == []


def test_peer_pages_ranks_stockists_first():
    peers = peer_pages(fixture("roaster_home.html"), HOME_URL)
    assert peers == [
        "https://emberlanecoffee-nz.com/pages/stockists",
        "https://emberlanecoffee-nz.com/pages/wholesale",
    ]


def test_peer_pages_excludes_self_and_respects_limit():
    html = "".join(f'<a href="/links/{i}">Links {i}</a>' for i in range(6))
    peers = peer_pages(html, "https://emberlanecoffee-nz.com/links/0", limit=3)
    assert len(peers) == 3
    assert "https://emberlanecoffee-nz.com/links/0" not in peers


def test_simhash_is_64_bit_and_stable():
    value = simhash("small batch coffee roasted in a converted garage")
    assert 0 <= value < 2**64
    assert value == simhash("small batch coffee roasted in a converted garage")


def test_simhash_handles_short_text():
    assert isinstance(simhash("hello"), int)
    assert isinstance(simhash(""), int)


def test_near_duplicate_tolerates_small_edits():
    text = extract_text(fixture("cafe_menu.html"))
    assert near_duplicate(simhash(text), simhash(text + " footer"))


def test_unrelated_pages_are_not_near_duplicates():
    cafe = simhash(extract_text(fixture("cafe_menu.html")))
    parked = simhash(extract_text(fixture("parked_domain.html")))
    assert not near_duplicate(cafe, parked)
