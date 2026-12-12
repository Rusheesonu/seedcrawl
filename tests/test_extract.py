import time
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


def test_image_only_link_uses_alt_text():
    html = '<li><a href="https://logo-nz.com/"><img src="l.png" alt="Logo Cafe"></a></li>'
    (link,) = external_links(html, HOME_URL)
    assert link.anchor == "Logo Cafe"


def test_anchor_falls_back_to_aria_label_then_title():
    html = (
        '<a href="https://aria-nz.com/" aria-label="Aria Cafe"></a>'
        '<a href="https://title-nz.com/" title="Title Cafe"></a>'
    )
    assert [link.anchor for link in external_links(html, HOME_URL)] == ["Aria Cafe", "Title Cafe"]


def test_link_without_any_anchor_text_is_kept_with_context():
    html = '<li>Visit our friends at the corner <a href="https://blank-nz.com/"><img src="l.png"></a></li>'
    (link,) = external_links(html, HOME_URL)
    assert link.anchor == ""
    assert "friends" in link.context


def test_empty_anchor_with_bigger_context_does_not_drop_domain():
    html = (
        '<li>' + "long text " * 10 + '<a href="https://b-nz.com/"><img src="x.png"></a></li>'
        '<li><a href="https://b-nz.com/q">B</a></li>'
    )
    (link,) = external_links(html, HOME_URL)
    assert link.domain == "b-nz.com"


def test_base_href_is_honoured():
    html = '<base href="https://emberlanecoffee-nz.com/shop/"><a href="links">Our links</a>'
    assert peer_pages(html, HOME_URL) == ["https://emberlanecoffee-nz.com/shop/links"]


def test_non_http_base_href_is_ignored():
    html = '<base href="javascript:void(0)"><a href="/links">Our links</a>'
    assert peer_pages(html, HOME_URL) == ["https://emberlanecoffee-nz.com/links"]


def test_peer_keywords_match_whole_words_only():
    html = '<a href="/blinks">Blinks</a><a href="/our-links">Out</a><a href="/linkshare">x</a>'
    assert peer_pages(html, HOME_URL) == ["https://emberlanecoffee-nz.com/our-links"]


def test_many_links_in_one_block_extract_quickly():
    anchors = "".join(f'<a href="https://site{i}-nz.com/">Site {i}</a> ' for i in range(5000))
    start = time.monotonic()
    links = external_links(f"<div>{anchors}</div>", HOME_URL)
    assert len(links) == 5000
    assert time.monotonic() - start < 2
