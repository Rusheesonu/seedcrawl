from seedcrawl.fetch import FetchResult

from bench.seed_links import collect

PAGE = '<a href="https://roaster.com/">Roaster</a> <a href="https://shop.beans.co.uk/x">Beans</a> <a href="/about">us</a>'


class FakeFetcher:
    def __init__(self):
        self.fetched = []

    async def allowed(self, url: str) -> bool:
        return "private" not in url

    async def fetch(self, url: str) -> FetchResult:
        self.fetched.append(url)
        status = 404 if "gone" in url else 200
        return FetchResult(url, url, status, PAGE, "", None, None)


async def test_each_seed_is_fetched_once_and_its_link_domains_recorded():
    fetcher = FakeFetcher()

    pages = await collect(
        ["https://seed.com/list", "https://private.com/", "https://seed.com/gone"], fetcher, pause=0
    )

    assert fetcher.fetched == ["https://seed.com/list", "https://seed.com/gone"]
    assert pages == [
        {"url": "https://seed.com/list", "final_url": "https://seed.com/list", "status": 200,
         "domains": ["beans.co.uk", "roaster.com"]},
        {"url": "https://private.com/", "status": "robots", "domains": []},
        {"url": "https://seed.com/gone", "final_url": "https://seed.com/gone", "status": 404, "domains": []},
    ]
