"""The "How it works" page, the facts it shows and the benchmark files it reads."""

import json
import re
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest

from seedcrawl import config, crawl, fetch, frontier, judge, pages, priority
from seedcrawl.api import create_app
from seedcrawl.config import Settings
from seedcrawl.pages import page_facts

STATIC = Path(__file__).parents[1] / "seedcrawl" / "static"


async def page_client(**settings):
    # The pages need no database: a pool that is never used is enough.
    app = create_app(Settings(_env_file=None, **settings), pool=object())
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api")


@pytest.fixture
async def client():
    async with await page_client() as http:
        yield http


@pytest.fixture
def bench_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "BENCH_DIR", tmp_path)
    return tmp_path


async def test_how_page_is_served_with_the_page_csp(client):
    response = await client.get("/how")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["content-security-policy"] == pages.PAGE_CSP
    assert 'src="how.js"' in response.text and 'href="app.css"' in response.text


async def test_how_with_a_trailing_slash_redirects(client):
    response = await client.get("/how/?x=1")
    assert response.status_code == 308
    assert response.headers["location"] == "/how?x=1"


@pytest.mark.parametrize("path, content_type", [("/how.js", "text/javascript"), ("/how.css", "text/css")])
async def test_how_assets_are_served_and_revalidated(client, path, content_type):
    response = await client.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(content_type)
    assert response.headers["cache-control"] == "no-cache"


async def test_results_json_is_not_found_when_absent(client, bench_dir):
    response = await client.get("/results.json")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_results_json_is_served_when_present(client, bench_dir):
    (bench_dir / "results.json").write_text('{"runs": [], "chaos": [], "curves": {}}\n')
    response = await client.get("/results.json")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["cache-control"] == "no-cache"
    assert response.json() == {"runs": [], "chaos": [], "curves": {}}


async def test_the_curves_image_is_not_served(client, bench_dir):
    (bench_dir / "curves.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    assert (await client.get("/curves.png")).status_code == 404


async def test_config_carries_the_page_facts(client):
    lines = (await client.get("/config.js")).text.splitlines()
    assert f"window.SEEDCRAWL_FACTS = {json.dumps(page_facts())};" in lines


def test_page_facts_are_the_values_the_code_runs_with():
    facts = page_facts()
    settings = crawl.CrawlSettings()
    assert facts["judge_model"] == config.JUDGE_MODEL
    assert facts["usd_per_mtok"] == {
        "input": config.HAIKU_INPUT_USD_PER_MTOK, "output": config.HAIKU_OUTPUT_USD_PER_MTOK,
    }
    assert facts["weights"] == {
        "anchor": config.W_ANCHOR, "parent": config.W_PARENT, "inlink": config.W_INLINK, "hops": config.W_HOPS,
    }
    assert facts["max_hops"] == config.MAX_HOPS
    assert facts["host_delay_seconds"] == config.HOST_DELAY_SECONDS == settings.host_delay
    assert facts["max_pages_per_domain"] == config.MAX_PAGES_PER_DOMAIN
    assert facts["limits"] == {
        "seeds": config.MAX_SEEDS_PER_JOB, "pages": config.MAX_PAGES_PER_JOB, "usd": f"{config.MAX_USD_PER_JOB:.2f}",
        "minutes": config.MAX_MINUTES_PER_JOB, "running_jobs_per_key": config.MAX_RUNNING_JOBS_PER_KEY,
    }
    assert facts["lease_seconds"] == settings.lease_seconds
    assert facts["renew_every_seconds"] == settings.lease_seconds / 3
    assert facts["janitor_interval_seconds"] == settings.janitor_interval
    assert facts["max_attempts"] == frontier.MAX_ATTEMPTS
    assert facts["max_reap_attempts"] == frontier.MAX_REAP_ATTEMPTS
    assert facts["min_readable_chars"] == judge.MIN_READABLE_CHARS
    assert facts["max_page_chars"] == judge.MAX_PAGE_CHARS
    assert facts["max_reason_words"] == judge.MAX_REASON_WORDS
    assert facts["simhash_min_words"] == crawl.SIMHASH_MIN_WORDS
    assert facts["max_terms"] == priority.MAX_TERMS
    assert facts["phrase_weight"] == priority.PHRASE_WEIGHT
    assert facts["anchor_full_share"] == priority.FULL_SCORE_SHARE
    assert facts["robots_ttl_seconds"] == fetch.ROBOTS_TTL_SECONDS
    assert facts["fetch_timeout_seconds"] == fetch.TIMEOUT_SECONDS
    assert facts["max_redirects"] == fetch.MAX_REDIRECTS
    assert facts["max_body_bytes"] == fetch.MAX_BODY_BYTES
    assert facts["allowed_ports"] == [80, 443]
    assert facts["curve_every_pages"] == crawl.CURVE_EVERY_PAGES


def test_inlink_score_is_full_exactly_at_the_stated_count():
    full_at = page_facts()["inlink_full_at"]
    assert priority.inlink_score(full_at) == 1.0
    assert priority.inlink_score(full_at - 1) < 1.0


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        self._skip += tag in {"script", "style"}

    def handle_endtag(self, tag):
        self._skip -= tag in {"script", "style"}

    def handle_data(self, data):
        if not self._skip:
            self.text.append(data)


def test_how_page_types_no_numbers_of_its_own():
    """Every figure on the page comes from config.js, results.json or the job API."""
    parser = _VisibleText()
    parser.feed((STATIC / "how.html").read_text())
    text = " ".join(parser.text)
    # Digits inside a word (IPv6) are names, not figures.
    assert not re.search(r"(?<![A-Za-z])\d", text), re.findall(r".{0,30}(?<![A-Za-z])\d.{0,30}", text)


def test_how_aria_labels_type_no_numbers():
    labels = re.findall(r'aria-label="([^"]*)"', (STATIC / "how.html").read_text())
    assert labels
    for text in labels:
        assert not re.search(r"(?<![A-Za-z])\d", text), text


def test_how_script_labels_type_no_numbers():
    """String literals that read as words carry no figures; those come from the data."""
    source = (STATIC / "how.js").read_text()
    prose = [lit for lit in re.findall(r'"([^"\n]*)"', source) if re.search(r"[A-Za-z]{2,} [A-Za-z]{2,}", lit)]
    assert len(prose) > 20
    for text in prose:
        assert not re.search(r"(?<![A-Za-z])\d", text), text


@pytest.mark.parametrize("name", ["how.js"])
def test_how_script_never_parses_text_as_html(name):
    source = (STATIC / name).read_text()
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in source


def test_watch_page_links_to_how_it_works():
    html = (STATIC / "index.html").read_text()
    assert html.count('data-link="how"') == 2


async def test_about_page_links_to_how_it_works(client):
    assert 'href="/how"' in (await client.get("/about")).text


def test_how_shows_the_tuning_note_from_results_json():
    html = (STATIC / "how.html").read_text()
    frontier = html.split('id="frontier-title"', 1)[1].split("</section>", 1)[0]
    assert 'id="tuning-note"' in frontier
    source = (STATIC / "how.js").read_text()
    assert source.count("data.tuning_note") >= 1
    assert '$("tuning-note")' in source
