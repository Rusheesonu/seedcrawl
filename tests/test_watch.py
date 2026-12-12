"""The start and watch pages the API serves from seedcrawl/static."""

import hashlib
import re
from pathlib import Path

import httpx
import pytest

from seedcrawl.api import create_app
from seedcrawl.config import Settings

STATIC = Path(__file__).parents[1] / "seedcrawl" / "static"
SECRET_PATTERNS = [
    re.compile(r"sc_[A-Za-z0-9_-]{20,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]+"),
    re.compile(r"Bearer\s+[A-Za-z0-9_-]{8,}"),
]


async def page_client(**settings):
    # The pages need no database: a pool that is never used is enough.
    app = create_app(Settings(_env_file=None, **settings), pool=object())
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api")


@pytest.fixture
async def client():
    async with await page_client() as http:
        yield http


async def test_start_page_is_the_app(client):
    response = await client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert 'src="app.js"' in response.text and 'href="app.css"' in response.text


async def test_watch_page_serves_the_same_html_for_any_job(client):
    start = await client.get("/")
    watch = await client.get("/jobs/QiW2eO25mbOS2F9RWzeIVw")
    assert watch.status_code == 200
    assert watch.headers["content-type"].startswith("text/html")
    assert watch.text == start.text


async def test_pages_have_a_csp_that_forbids_inline_script(client):
    for path in ("/", "/jobs/abc"):
        csp = (await client.get(path)).headers["content-security-policy"]
        assert "script-src 'self'" in csp and "unsafe-inline" not in csp.split("style-src")[0]
        assert "frame-ancestors 'none'" in csp


@pytest.mark.parametrize("path, content_type", [
    ("/app.js", "text/javascript"),
    ("/config.js", "text/javascript"),
    ("/app.css", "text/css"),
    ("/vendor/d3-force.min.js", "text/javascript"),
    ("/jobs/app.js", "text/javascript"),
    ("/jobs/app.css", "text/css"),
    ("/jobs/config.js", "text/javascript"),
])
async def test_assets_are_served_with_their_content_types(client, path, content_type):
    response = await client.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(content_type)


async def test_watch_url_with_a_trailing_slash_redirects(client):
    response = await client.get("/jobs/abc/?x=1")
    assert response.status_code == 308
    assert response.headers["location"] == "/jobs/abc?x=1"


@pytest.mark.parametrize("path", ["/", "/jobs/abc", "/app.js", "/app.css", "/config.js"])
async def test_app_files_are_revalidated(client, path):
    assert (await client.get(path)).headers["cache-control"] == "no-cache"


async def test_config_points_the_page_at_its_own_origin(client):
    response = await client.get("/config.js")
    assert response.headers["content-type"].startswith("text/javascript")
    assert response.text.splitlines()[:3] == [
        'window.SEEDCRAWL_API = "";', 'window.SEEDCRAWL_MODE = "api";', "window.SEEDCRAWL_OPEN = false;",
    ]


async def test_config_carries_optional_settings_as_json_strings():
    readme = 'https://example.org/README.md"</script>'
    async with await page_client(open_access=True, example_job="QiW2eO25mbOS2F9RWzeIVw",
                                 readme_url=readme) as http:
        lines = (await http.get("/config.js")).text.splitlines()
    assert "window.SEEDCRAWL_OPEN = true;" in lines
    assert 'window.SEEDCRAWL_OPEN_LIMITS = {"pages": 300, "usd": "0.25", "minutes": 10, "running": 2, "per_address": 1, "daily_usd": "2.00"};' in lines
    assert 'window.SEEDCRAWL_README = "https://example.org/README.md\\"</script>";' in lines
    assert 'window.SEEDCRAWL_EXAMPLE_JOB = "QiW2eO25mbOS2F9RWzeIVw";' in lines


def test_vendor_files_match_their_recorded_hashes():
    readme = (STATIC / "vendor" / "README.md").read_text()
    recorded = dict(re.findall(r"\| (\S+\.js) \| \S+ \| ([0-9a-f]{64}) \|", readme))
    files = sorted(path.name for path in (STATIC / "vendor").glob("*.js"))
    assert sorted(recorded) == files
    for name in files:
        assert hashlib.sha256((STATIC / "vendor" / name).read_bytes()).hexdigest() == recorded[name], name


async def test_unknown_paths_keep_the_api_error_shape(client):
    response = await client.get("/v1/nothing-here")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def static_texts() -> dict[str, str]:
    return {
        str(path.relative_to(STATIC)): path.read_text()
        for path in STATIC.rglob("*")
        if path.suffix in {".html", ".js", ".css"}
    }


def test_static_files_hold_no_secrets():
    for name, text in static_texts().items():
        for pattern in SECRET_PATTERNS:
            assert not pattern.search(text), f"{name} matches {pattern.pattern}"


def test_static_files_have_no_em_dashes():
    for name, text in static_texts().items():
        assert chr(0x2014) not in text, name


def test_app_never_parses_api_text_as_html():
    source = (STATIC / "app.js").read_text()
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in source


def test_api_key_lives_in_session_storage_only():
    source = (STATIC / "app.js").read_text()
    assert "sessionStorage" in source
    assert not re.search(r"localStorage\.\w+\([^)]*key", source, re.IGNORECASE)
