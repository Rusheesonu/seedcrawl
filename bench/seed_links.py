"""Record which domains each seed page of a vertical links to.

    python -m bench.seed_links --vertical coffee

Fetches only the vertical's seed URLs, once each, through the crawler's own
Fetcher (robots.txt respected, one request at a time, a pause between
pages), and writes bench/verticals/<vertical>.seed_links.json. The report
uses it to leave known domains a seed page already links to out of the
"beyond seed pages" recall, with one denominator for every run of the
vertical. Run it again whenever the seeds change.
"""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from seedcrawl.extract import external_links
from seedcrawl.fetch import FetchResult, Fetcher

from bench.runs import VERTICALS_DIR, load_vertical, settings

PAUSE_SECONDS = 2.0


class SeedFetcher(Protocol):
    async def allowed(self, url: str) -> bool: ...
    async def fetch(self, url: str) -> FetchResult: ...


async def collect(seeds: list[str], fetcher: SeedFetcher, pause: float = PAUSE_SECONDS) -> list[dict]:
    """One entry per seed: its status and the external domains it links to."""
    pages = []
    for i, url in enumerate(seeds):
        if i:
            await asyncio.sleep(pause)
        if not await fetcher.allowed(url):
            pages.append({"url": url, "status": "robots", "domains": []})
            continue
        page = await fetcher.fetch(url)
        links = external_links(page.html, page.final_url) if page.html and page.status < 400 else []
        pages.append({
            "url": url,
            "final_url": page.final_url,
            "status": page.status,
            "domains": sorted({link.domain for link in links}),
        })
    return pages


def seed_links_path(vertical: str, verticals_dir: Path = VERTICALS_DIR) -> Path:
    return verticals_dir / f"{vertical}.seed_links.json"


def load_seed_links(vertical: str, verticals_dir: Path = VERTICALS_DIR) -> dict | None:
    path = seed_links_path(vertical, verticals_dir)
    return json.loads(path.read_text()) if path.is_file() else None


async def _record(vertical: str) -> Path:
    user_agent = settings().user_agent
    fetcher = Fetcher(user_agent)
    try:
        pages = await collect(load_vertical(vertical)["seeds"], fetcher)
    finally:
        await fetcher.aclose()
    record = {"fetched_at": datetime.now(UTC).isoformat(), "user_agent": user_agent, "pages": pages}
    path = seed_links_path(vertical)
    path.write_text(json.dumps(record, indent=2) + "\n")
    return path


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.seed_links", description=__doc__.splitlines()[0])
    parser.add_argument("--vertical", required=True)
    args = parser.parse_args(argv)
    print(asyncio.run(_record(args.vertical)))


if __name__ == "__main__":
    main()
