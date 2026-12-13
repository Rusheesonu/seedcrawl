"""Settings that are derived from other settings: the crawler's user agent and the about page's contact line."""

from importlib.metadata import version

import httpx
import pytest

from seedcrawl.api import create_app
from seedcrawl.config import Settings

TOKEN = f"seedcrawl/{version('seedcrawl')}"
README = "https://github.com/example/seedcrawl#readme"


def user_agent(**settings) -> str:
    return Settings(_env_file=None, **settings).user_agent


def test_user_agent_links_the_about_page_of_a_public_host():
    agent = user_agent(public_base_url="https://crawler.example.org/", readme_url=README)
    assert agent == f"{TOKEN} (+https://crawler.example.org/about)"


@pytest.mark.parametrize("base", [
    "http://localhost:8000",
    "http://api.localhost",
    "http://127.0.0.1:8000",
    "http://10.0.0.5",
    "http://[::1]:8000",
    "not a url",
    "",
])
def test_user_agent_falls_back_to_the_readme_for_a_host_that_is_not_public(base):
    assert user_agent(public_base_url=base, readme_url=README) == f"{TOKEN} (+{README})"


def test_user_agent_is_the_plain_token_with_no_public_page_to_link():
    agent = user_agent(public_base_url="http://localhost:8000")
    assert agent == TOKEN
    assert "localhost" not in agent and "None" not in agent


async def about_page(**settings) -> str:
    # The about page needs no database: a pool that is never used is enough.
    app = create_app(Settings(_env_file=None, **settings), pool=object())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http:
        return (await http.get("/about")).text


async def test_about_page_sends_problem_reports_to_the_readme():
    assert f'<a href="{README}">' in await about_page(readme_url=README)


async def test_about_page_says_plainly_when_no_contact_is_set():
    text = await about_page()
    assert "README" not in text
    assert "No contact address is set for this copy of seedcrawl" in text
