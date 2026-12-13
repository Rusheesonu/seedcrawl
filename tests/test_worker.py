"""End-to-end crawls of a fake web with real Postgres, a fake judge and real worker loops.

The web lives in tests/fixtures/web/<host>/<file>: "/" serves index.html,
"/name" serves name.html, and a path with an extension serves that file.
Anything else is a 404. Hostnames resolve to one public address, except the
ones listed below.
"""

import asyncio
import re
import threading
import time
import uuid
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from seedcrawl import db, frontier, janitor, jobs, netguard, worker
from seedcrawl import crawl as crawl_module
from seedcrawl.crawl import Crawler, CrawlSettings, charge, from_bigint, to_bigint
from seedcrawl.extract import simhash
from seedcrawl.config import MAX_HOPS, MAX_PAGES_PER_DOMAIN
from seedcrawl.fetch import FetchResult, Fetcher, extract_text
from seedcrawl.jobs import Budget, JobRejected
from seedcrawl.judge import MIN_READABLE_CHARS
from seedcrawl.llm import JudgeCallError, ToolResult

WEB = Path(__file__).parent / "fixtures" / "web"
PUBLIC_IP = "93.184.216.34"
PRIVATE_HOSTS = {"lanternhq-intranet.com": "10.0.0.7"}
UNRESOLVABLE_HOSTS = {"nowhere-coffee.com"}
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".txt": "text/plain", ".pdf": "application/pdf"}

SETTINGS = CrawlSettings(
    host_delay=0,
    lease_seconds=30,
    daily_cap=Decimal("10"),
    idle_sleep=(0.01, 0.02),
    janitor_interval=0.05,
)
BUDGET = Budget(pages=500, usd=Decimal("1.00"), minutes=5)
LOOKING_FOR = "independent coffee roasters that sell beans online"
TERMS = ["coffee", "roaster", "espresso", "single origin", "beans"]
EXPANSION_USD = Decimal("0.0004")
JUDGE_USD = Decimal("0.001")
MARKER = "roastery"
LIST_MARKER = "directory"

SEEDS = ["https://larkspur-roasters.com/", "https://tidewell-coffee.com/"]
RELEVANT = {
    "ashgrove-roastery.com",
    "brindle-beans.com",
    "copperkettle-coffee.com",
    "driftwood-roast.com",
    "elmstead-espresso.com",
    "fernhollow-coffee.com",
}
IRRELEVANT = {"granite-hardware.com", "harborview-dental.com", "ironleaf-bikes.com", "juniper-accounting.com"}
PARKED = "kestrel-domains.com"
PRIVATE = "lanternhq-intranet.com"
EXPECTED_VERDICTS = (
    {domain: "relevant" for domain in RELEVANT}
    | {domain: "irrelevant" for domain in IRRELEVANT | {PARKED}}
    | {PRIVATE: "blocked"}
)


class FakeJudge:
    """Expands to fixed terms; calls a page relevant when its text has the marker word.

    A page mentioning LIST_MARKER is a list of such sites. `delay` makes each
    verdict slow; `fail_usd` makes every verdict a paid failure.
    """

    def __init__(self, delay=0.0, fail_usd=None):
        self.judged = []
        self.delay = delay
        self.fail_usd = fail_usd

    async def tool_call(self, *, system, prompt, tool, max_tokens):
        if tool["name"] == "report_terms":
            return ToolResult({"terms": TERMS}, float(EXPANSION_USD))
        domain, text = re.search(r'<page domain="([^"]+)">(.*)</page>', prompt, re.S).groups()
        self.judged.append(domain)
        await asyncio.sleep(self.delay)
        if self.fail_usd is not None:
            raise JudgeCallError("no tool_use block", usd=float(self.fail_usd))
        relevant = MARKER in text.lower()
        verdict = {
            "relevant": relevant,
            "confidence": 0.9 if relevant else 0.1,
            "is_list_of_such_sites": LIST_MARKER in text.lower(),
            "reason": "Roasts and sells coffee." if relevant else "Not a coffee roaster.",
        }
        return ToolResult(verdict, float(JUDGE_USD))


class FakeWeb:
    """Serves tests/fixtures/web, plus HTML pages a test adds to `pages` by (host, path)."""

    def __init__(self):
        self.requests = []
        self.before_response = None
        self.pages = {}

    async def handle(self, request):
        host, path = request.headers["host"], request.url.path
        self.requests.append((host, path))
        if self.before_response is not None:
            await self.before_response(host, path)
        if (host, path) in self.pages:
            content_type = CONTENT_TYPES[".txt" if path.endswith(".txt") else ".html"]
            return httpx.Response(200, headers={"content-type": content_type}, text=self.pages[host, path])
        file = WEB / host / _file_name(path)
        if not file.is_file():
            return httpx.Response(404, headers={"content-type": CONTENT_TYPES[".html"]}, text="not found")
        return httpx.Response(200, headers={"content-type": CONTENT_TYPES[file.suffix]}, content=file.read_bytes())

    def fetcher(self):
        return Fetcher("seedcrawl-test", transport_factory=lambda: httpx.MockTransport(self.handle))


def _file_name(path):
    name = path.strip("/") or "index"
    return name if Path(name).suffix else f"{name}.html"


@pytest.fixture
def fake_dns(monkeypatch):
    def resolve(host):
        if host in UNRESOLVABLE_HOSTS:
            raise netguard.DnsFailure(host)
        return [PRIVATE_HOSTS.get(host, PUBLIC_IP)]

    monkeypatch.setattr(netguard, "_resolve", resolve)


@pytest.fixture
def pool(conn, _schema_ready):
    with db.pool(_schema_ready, size=6) as connection_pool:
        yield connection_pool


async def crawl(pool, judge, web, job_ids, workers=2, timeout=15.0, settings=SETTINGS, with_janitor=True):
    """Run real worker loops (and a janitor) until every job has finished."""
    fetcher = web.fetcher()
    stop = asyncio.Event()
    tasks = [
        asyncio.create_task(worker.run(f"w{i}", pool, judge, stop, fetcher=fetcher, settings=settings))
        for i in range(workers)
    ]
    if with_janitor:
        tasks.append(asyncio.create_task(janitor.janitor(pool, judge, stop, settings)))
    try:
        async with asyncio.timeout(timeout):
            while not await asyncio.to_thread(_all_finished, pool, job_ids):
                await asyncio.sleep(0.02)
    finally:
        stop.set()
        await asyncio.gather(*tasks)
        await fetcher.aclose()


def _all_finished(pool, job_ids):
    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT count(*) FROM jobs WHERE id = ANY(%s) AND status NOT IN ('queued', 'running')",
            (job_ids,),
        ).fetchone()
    return rows[0] == len(job_ids)


def job_status(conn, job_id):
    return conn.execute("SELECT status, stop_reason FROM jobs WHERE id = %s", (job_id,)).fetchone()


def discovered(conn, job_id):
    rows = conn.execute(
        "SELECT domain, status, found_from, reason FROM domains WHERE job_id = %s AND hops >= 1",
        (job_id,),
    ).fetchall()
    return {domain: (status, found_from, reason) for domain, status, found_from, reason in rows}


def judged_events(conn, job_id):
    rows = conn.execute(
        "SELECT payload->>'domain' FROM events WHERE job_id = %s AND type = 'domain_judged'", (job_id,)
    ).fetchall()
    return [domain for (domain,) in rows]


async def test_discovers_mini_web(conn, pool, fake_dns):
    judge = FakeJudge()
    job_id = jobs.create_job(conn, None, SEEDS, LOOKING_FOR, BUDGET)

    await crawl(pool, judge, FakeWeb(), [job_id])

    assert job_status(conn, job_id) == ("done", "frontier_empty")
    found = discovered(conn, job_id)
    assert {domain: status for domain, (status, _, _) in found.items()} == EXPECTED_VERDICTS
    for domain in RELEVANT:
        _, found_from, reason = found[domain]
        assert found_from.startswith("https://") and reason
    assert found[PARKED][2] == "parked"
    assert found[PRIVATE][2] == "unsafe_host"
    # Granite Hardware links to a roaster, but irrelevant sites are not expanded.
    assert "nimbus-coffee.com" not in found
    assert sorted(judged_events(conn, job_id)) == sorted(EXPECTED_VERDICTS)

    pages, usd, logged, uncommitted = conn.execute(
        """SELECT j.pages_fetched, j.usd_spent, count(f.id), count(f.id) FILTER (WHERE NOT f.committed)
           FROM jobs j JOIN fetch_log f ON f.job_id = j.id WHERE j.id = %s GROUP BY j.id""",
        (job_id,),
    ).fetchone()
    assert pages == logged and uncommitted == 0
    assert usd == EXPANSION_USD + JUDGE_USD * len(judge.judged)
    assert conn.execute(
        "SELECT count(*) FROM frontier WHERE job_id = %s AND state <> 'done'", (job_id,)
    ).fetchone()[0] == 0


async def test_domain_found_by_two_workers_at_once_is_judged_once(conn, pool, fake_dns):
    """Review Focus 2: both seeds link to Ashgrove and are fetched at the same moment."""
    judge = FakeJudge()
    web = FakeWeb()
    both_seeds_in_flight = asyncio.Barrier(2)

    async def hold_seed_pages(host, path):
        if path == "/" and f"https://{host}/" in SEEDS:
            async with asyncio.timeout(5):
                await both_seeds_in_flight.wait()

    web.before_response = hold_seed_pages
    job_id = jobs.create_job(conn, None, SEEDS, LOOKING_FOR, BUDGET)

    await crawl(pool, judge, web, [job_id], workers=2)

    domain = "ashgrove-roastery.com"
    inlinks, status = conn.execute(
        "SELECT inlinks_relevant, status FROM domains WHERE job_id = %s AND domain = %s", (job_id, domain)
    ).fetchone()
    assert (inlinks, status) == (2, "relevant")
    assert judge.judged.count(domain) == 1
    assert judged_events(conn, job_id).count(domain) == 1
    assert conn.execute(
        "SELECT count(*) FROM frontier WHERE job_id = %s AND domain = %s AND kind = 'home'", (job_id, domain)
    ).fetchone()[0] == 1
    sources = conn.execute(
        "SELECT src_domain FROM links WHERE job_id = %s AND dst_domain = %s ORDER BY 1", (job_id, domain)
    ).fetchall()
    assert sources == [("larkspur-roasters.com",), ("tidewell-coffee.com",)]


async def test_fifo_and_priority_same_result_set_on_full_crawl(conn, pool, fake_dns):
    judge = FakeJudge()
    by_priority = jobs.create_job(conn, None, SEEDS, LOOKING_FOR, BUDGET, mode="priority")
    by_fifo = jobs.create_job(conn, None, SEEDS, LOOKING_FOR, BUDGET, mode="fifo")

    await crawl(pool, judge, FakeWeb(), [by_priority, by_fifo], workers=3)

    priority_result = {domain: status for domain, (status, _, _) in discovered(conn, by_priority).items()}
    fifo_result = {domain: status for domain, (status, _, _) in discovered(conn, by_fifo).items()}
    assert priority_result == fifo_result == EXPECTED_VERDICTS
    assert job_status(conn, by_fifo) == job_status(conn, by_priority) == ("done", "frontier_empty")


async def test_dead_seeds_finish(conn, pool, fake_dns):
    """Review Focus 3: every seed is missing, unresolvable, robots-disallowed or not HTML."""
    dead_seeds = [
        "https://deadleaf-coffee.com/",
        "https://nowhere-coffee.com/",
        "https://stillwater-coffee.com/",
        "https://saltmarsh-coffee.com/menu.pdf",
    ]
    started = time.monotonic()
    job_id = jobs.create_job(conn, None, dead_seeds, LOOKING_FOR, BUDGET)

    await crawl(pool, FakeJudge(), FakeWeb(), [job_id], timeout=5.0)

    assert time.monotonic() - started < 5.0
    assert job_status(conn, job_id) == ("done", "frontier_empty")
    assert discovered(conn, job_id) == {}


async def test_js_only_unreadable(conn, pool, fake_dns):
    """Review Focus 5: a near-empty homepage is judged on one more page, else unreadable."""
    judge = FakeJudge()
    web = FakeWeb()
    job_id = jobs.create_job(conn, None, ["https://rowan-coffee-club.com/"], LOOKING_FOR, BUDGET)

    await crawl(pool, judge, web, [job_id])

    found = discovered(conn, job_id)
    assert found["quietpine-coffee.com"][0] == "unreadable"
    assert "quietpine-coffee.com" not in judge.judged
    assert ("quietpine-coffee.com", "/about") in web.requests
    # The second page is the first peer page when the homepage has one.
    assert found["mossbank-coffee.com"][0] == "relevant"
    assert ("mossbank-coffee.com", "/partners") in web.requests
    assert judge.judged.count("mossbank-coffee.com") == 1


async def test_fenced_worker_writes_nothing(conn, pool, fake_dns):
    judge = FakeJudge()
    job_id = jobs.create_job(conn, None, SEEDS[:1], LOOKING_FOR, BUDGET)
    assert await jobs.start_job(conn, job_id, judge, SETTINGS.daily_cap)
    home = "https://ashgrove-roastery.com/"
    frontier.claim_domain(conn, job_id, "ashgrove-roastery.com", 1, SEEDS[0], "a roaster", 0.5)
    frontier.enqueue(conn, job_id, home, "ashgrove-roastery.com", "home", 2.0)
    lease = frontier.lease(conn, "slow-worker", lease_seconds=30)
    assert lease.url == home

    async def lease_expires_mid_fetch(host, path):
        if path == "/":
            conn.execute("UPDATE frontier SET lease_expires_at = now() - interval '1 second' WHERE id = %s", (lease.id,))
            frontier.reap(conn)

    web = FakeWeb()
    web.before_response = lease_expires_mid_fetch
    fetcher = web.fetcher()
    committed = await Crawler(pool, fetcher, judge, SETTINGS).process(lease, "slow-worker")
    await fetcher.aclose()

    assert committed is False
    assert judge.judged == ["ashgrove-roastery.com"]
    assert conn.execute(
        "SELECT status, judged_at FROM domains WHERE job_id = %s AND domain = 'ashgrove-roastery.com'", (job_id,)
    ).fetchone() == ("candidate", None)
    assert conn.execute("SELECT count(*) FROM domains WHERE job_id = %s", (job_id,)).fetchone()[0] == 2
    assert conn.execute("SELECT state FROM frontier WHERE id = %s", (lease.id,)).fetchone() == ("queued",)
    assert conn.execute("SELECT count(*) FROM frontier WHERE job_id = %s", (job_id,)).fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM links WHERE job_id = %s", (job_id,)).fetchone()[0] == 0
    assert judged_events(conn, job_id) == []
    assert conn.execute(
        "SELECT url, status_code, committed FROM fetch_log WHERE job_id = %s", (job_id,)
    ).fetchall() == [(home, 200, False)]
    # The work was done and paid for, so it is reported even though the result was dropped.
    assert conn.execute("SELECT pages_fetched, usd_spent FROM jobs WHERE id = %s", (job_id,)).fetchone() == (
        1,
        EXPANSION_USD + JUDGE_USD,
    )


def test_curve_event_every_50_pages(conn):
    job_id = jobs.create_job(conn, None, SEEDS[:1], LOOKING_FOR, BUDGET)
    conn.execute("UPDATE jobs SET status = 'running', pages_fetched = 48 WHERE id = %s", (job_id,))
    lease = frontier.lease(conn, "w")
    for _ in range(3):
        crawl_module._start_fetch(conn, lease, "w", lease.url)
    curves = conn.execute(
        "SELECT payload FROM events WHERE job_id = %s AND type = 'curve'", (job_id,)
    ).fetchall()
    assert curves == [({"pages": 50, "relevant": 0},)]


@pytest.mark.parametrize(
    "seeds, budget, mode",
    [
        ([], BUDGET, "priority"),
        (["ftp://larkspur-roasters.com/"], BUDGET, "priority"),
        (SEEDS * 11, BUDGET, "priority"),
        (SEEDS, Budget(pages=5001, usd=Decimal("1"), minutes=5), "priority"),
        (SEEDS, Budget(pages=10, usd=Decimal("3.01"), minutes=5), "priority"),
        (SEEDS, Budget(pages=10, usd=Decimal("1"), minutes=31), "priority"),
        (SEEDS, BUDGET, "random"),
    ],
)
def test_create_job_rejects_requests_over_limits(conn, seeds, budget, mode):
    with pytest.raises(JobRejected):
        jobs.create_job(conn, None, seeds, LOOKING_FOR, budget, mode=mode)


def test_create_job_limits_active_jobs_per_key(conn):
    key_id = conn.execute("INSERT INTO api_keys (name) VALUES ('k') RETURNING id").fetchone()[0]
    jobs.create_job(conn, key_id, SEEDS, LOOKING_FOR, BUDGET)
    jobs.create_job(conn, key_id, SEEDS, LOOKING_FOR, BUDGET)
    with pytest.raises(JobRejected):
        jobs.create_job(conn, key_id, SEEDS, LOOKING_FOR, BUDGET)


def test_create_job_records_seeds(conn):
    job_id = jobs.create_job(conn, None, ["https://Larkspur-Roasters.com", SEEDS[0]], LOOKING_FOR, BUDGET)
    assert conn.execute("SELECT status FROM jobs WHERE id = %s", (job_id,)).fetchone() == ("queued",)
    assert conn.execute(
        "SELECT url, kind, priority FROM frontier WHERE job_id = %s", (job_id,)
    ).fetchall() == [(SEEDS[0], "seed", 1.0)]
    assert conn.execute(
        "SELECT domain, status, confidence, reason, hops, found_from FROM domains WHERE job_id = %s", (job_id,)
    ).fetchall() == [("larkspur-roasters.com", "relevant", 1.0, "seed", 0, None)]


async def test_home_out_of_attempts_gets_an_error_verdict(conn, pool, fake_dns):
    """A homepage whose leases kept dying must not leave its domain a candidate forever."""
    judge = FakeJudge()
    job_id = jobs.create_job(conn, None, SEEDS[:1], LOOKING_FOR, BUDGET)
    assert await jobs.start_job(conn, job_id, judge, SETTINGS.daily_cap)
    conn.execute("UPDATE frontier SET state = 'done' WHERE job_id = %s", (job_id,))
    frontier.claim_domain(conn, job_id, "brindle-beans.com", 1, SEEDS[0], "a roaster", 0.5)
    frontier.enqueue(conn, job_id, "https://brindle-beans.com/", "brindle-beans.com", "home", 0.5)
    conn.execute("UPDATE frontier SET state = 'failed', attempts = 3 WHERE job_id = %s AND kind = 'home'", (job_id,))

    await crawl(pool, judge, FakeWeb(), [job_id], timeout=5.0)

    assert conn.execute(
        "SELECT status, reason FROM domains WHERE job_id = %s AND domain = 'brindle-beans.com'", (job_id,)
    ).fetchone() == ("error", "attempts_exhausted")
    assert judged_events(conn, job_id) == ["brindle-beans.com"]
    assert job_status(conn, job_id) == ("done", "frontier_empty")


async def test_worker_killed_mid_fetch_leaves_evidence(conn, pool, fake_dns):
    judge = FakeJudge()
    job_id = jobs.create_job(conn, None, SEEDS[:1], LOOKING_FOR, BUDGET)
    assert await jobs.start_job(conn, job_id, judge, SETTINGS.daily_cap)
    lease = frontier.lease(conn, "doomed-worker", lease_seconds=30)
    request_sent = asyncio.Event()

    async def hang(host, path):
        if path == "/":
            request_sent.set()
            await asyncio.Event().wait()

    web = FakeWeb()
    web.before_response = hang
    fetcher = web.fetcher()
    task = asyncio.create_task(Crawler(pool, fetcher, judge, SETTINGS).process(lease, "doomed-worker"))
    await asyncio.wait_for(request_sent.wait(), timeout=5)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await fetcher.aclose()

    assert conn.execute(
        "SELECT url, worker_id, status_code, committed FROM fetch_log WHERE job_id = %s", (job_id,)
    ).fetchall() == [(SEEDS[0], "doomed-worker", None, False)]
    assert conn.execute("SELECT pages_fetched FROM jobs WHERE id = %s", (job_id,)).fetchone() == (1,)
    assert conn.execute("SELECT state FROM frontier WHERE id = %s", (lease.id,)).fetchone() == ("leased",)


def test_events_for_one_job_commit_in_id_order(conn, _schema_ready):
    """A reader that follows events by id must never see a later id commit before an earlier one."""
    job_id = jobs.create_job(conn, None, SEEDS[:1], LOOKING_FOR, BUDGET)
    with db.connect(_schema_ready) as first, db.connect(_schema_ready) as second:

        def emit_second():
            with second.transaction():
                db.emit_event(second, job_id, "second", {})

        with first.transaction():
            db.emit_event(first, job_id, "first", {})
            other = threading.Thread(target=emit_second)
            other.start()
            other.join(0.3)
            assert other.is_alive(), "the second event committed while the first was still open"
        other.join(5)
    rows = conn.execute("SELECT type FROM events WHERE job_id = %s ORDER BY id", (job_id,)).fetchall()
    assert rows == [("first",), ("second",)]


def html_page(text, links=()):
    anchors = "".join(f'<p><a href="{url}">{anchor}</a></p>' for url, anchor in links)
    return f"<html><body><p>{text}</p>{anchors}</body></html>"


def roaster_text(name):
    return (
        f"{name} is a small roastery that roasts coffee to order every week, ships whole beans in "
        "recyclable bags and publishes the farm, variety and harvest date of every single lot it sells. "
        "Orders placed before noon leave the same day."
    )


async def start_with_seed(conn, judge, seed_url, budget=BUDGET):
    job_id = jobs.create_job(conn, None, [seed_url], LOOKING_FOR, budget)
    assert await jobs.start_job(conn, job_id, judge, SETTINGS.daily_cap)
    return job_id


def domain_row(conn, job_id, domain):
    return conn.execute(
        "SELECT status, reason, is_list, found_from, inlinks_relevant FROM domains WHERE job_id = %s AND domain = %s",
        (job_id, domain),
    ).fetchone()


async def test_long_lease_is_renewed_not_reaped(conn, pool, fake_dns):
    """Processing that outlives lease_seconds keeps its lease while a janitor reaps every 50 ms."""
    web = FakeWeb()
    web.pages["slowseed-coffee.com", "/"] = html_page("Our friends.", [("https://brindle-beans.com/", "Brindle")])
    judge = FakeJudge(delay=2.5)
    job_id = jobs.create_job(conn, None, ["https://slowseed-coffee.com/"], LOOKING_FOR, BUDGET)

    await crawl(pool, judge, web, [job_id], settings=replace(SETTINGS, lease_seconds=1))

    assert judge.judged == ["brindle-beans.com"]
    assert judged_events(conn, job_id) == ["brindle-beans.com"]
    assert conn.execute(
        "SELECT max(attempts) FROM frontier WHERE job_id = %s", (job_id,)
    ).fetchone() == (1,)
    assert conn.execute(
        "SELECT count(*), bool_and(committed) FROM fetch_log WHERE job_id = %s", (job_id,)
    ).fetchone() == (2, True)


async def test_lease_over_the_time_ceiling_is_given_back(conn, pool, fake_dns):
    judge = FakeJudge(delay=5)
    job_id = await start_with_seed(conn, judge, SEEDS[0])
    frontier.claim_domain(conn, job_id, "brindle-beans.com", 1, SEEDS[0], "a roaster", 0.5)
    frontier.enqueue(conn, job_id, "https://brindle-beans.com/", "brindle-beans.com", "home", 2.0)
    lease = frontier.lease(conn, "stuck-worker", lease_seconds=30)
    fetcher = FakeWeb().fetcher()

    crawler = Crawler(pool, fetcher, judge, replace(SETTINGS, max_lease_seconds=0.3))
    assert await crawler.process(lease, "stuck-worker") is False
    await fetcher.aclose()

    assert conn.execute("SELECT state, attempts, lease_token FROM frontier WHERE id = %s", (lease.id,)).fetchone() == (
        "queued",
        1,
        None,
    )
    assert domain_row(conn, job_id, "brindle-beans.com")[0] == "candidate"
    assert judged_events(conn, job_id) == []


async def test_pages_per_domain_cap(conn, pool, fake_dns):
    web = FakeWeb()
    host = "deepstock-coffee.com"
    for page in range(60):
        path = "/" if page == 0 else f"/stockists-{page}"
        children = range(4 * page + 1, 4 * page + 5)
        web.pages[host, path] = html_page("Stockists", [(f"/stockists-{child}", "stockists") for child in children])
    job_id = jobs.create_job(conn, None, [f"https://{host}/"], LOOKING_FOR, BUDGET)

    await crawl(pool, FakeJudge(), web, [job_id], timeout=20.0)

    assert conn.execute(
        "SELECT count(*), bool_and(state = 'done') FROM frontier WHERE job_id = %s AND domain = %s", (job_id, host)
    ).fetchone() == (MAX_PAGES_PER_DOMAIN, True)


async def test_no_domain_beyond_max_hops(conn, pool, fake_dns):
    web = FakeWeb()
    chain = [f"hop{hop}-coffee.com" for hop in range(MAX_HOPS + 2)]
    for host, next_host in zip(chain, chain[1:]):
        web.pages[host, "/"] = html_page(roaster_text(host), [(f"https://{next_host}/", "a friend")])
    job_id = jobs.create_job(conn, None, [f"https://{chain[0]}/"], LOOKING_FOR, BUDGET)

    await crawl(pool, FakeJudge(), web, [job_id])

    hops = dict(conn.execute("SELECT domain, hops FROM domains WHERE job_id = %s", (job_id,)).fetchall())
    assert hops == {host: hop for hop, host in enumerate(chain[: MAX_HOPS + 1])}
    assert domain_row(conn, job_id, chain[MAX_HOPS])[0] == "relevant"


async def test_list_site_is_expanded_even_when_irrelevant(conn, pool, fake_dns):
    web = FakeWeb()
    web.pages["listseed-coffee.com", "/"] = html_page("Seed.", [("https://beanmap-guide.com/", "a guide")])
    web.pages["beanmap-guide.com", "/"] = html_page(
        "A directory of places that sell coffee beans across the region, updated every month by our readers, "
        "with opening hours, maps and a short note on what each shop is best known for. Shops can ask "
        "to be added through the form at the bottom of the page.",
        [("https://listed-beans.com/", "Listed Beans")],
    )
    web.pages["listed-beans.com", "/"] = html_page(roaster_text("Listed Beans"))
    job_id = jobs.create_job(conn, None, ["https://listseed-coffee.com/"], LOOKING_FOR, BUDGET)

    await crawl(pool, FakeJudge(), web, [job_id])

    status, _, is_list, _, _ = domain_row(conn, job_id, "beanmap-guide.com")
    assert (status, is_list) == ("irrelevant", True)
    status, _, _, found_from, inlinks = domain_row(conn, job_id, "listed-beans.com")
    # Found through the list, but a link from an irrelevant site is no relevant inlink.
    assert (status, found_from, inlinks) == ("relevant", "https://beanmap-guide.com/", 0)


async def test_near_duplicate_skips_the_model(conn, pool, fake_dns):
    web = FakeWeb()
    twins = ["twinleaf-coffee.com", "twinbrook-coffee.com"]
    shared_text = " ".join(roaster_text("This shop") for _ in range(4))
    web.pages["twinseed-coffee.com", "/"] = html_page("Seed.", [(f"https://{host}/", "a twin") for host in twins])
    for host in twins:
        web.pages[host, "/"] = html_page(shared_text)
    judge = FakeJudge()
    job_id = jobs.create_job(conn, None, ["https://twinseed-coffee.com/"], LOOKING_FOR, BUDGET)

    await crawl(pool, judge, web, [job_id], workers=1)

    assert len(judge.judged) == 1
    judged, copy = judge.judged[0], next(host for host in twins if host != judge.judged[0])
    assert domain_row(conn, job_id, judged)[:2] == ("relevant", "Roasts and sells coffee.")
    assert domain_row(conn, job_id, copy)[:2] == ("irrelevant", f"near_duplicate:{judged}")
    stored = conn.execute(
        "SELECT simhash FROM domains WHERE job_id = %s AND domain = %s", (job_id, judged)
    ).fetchone()[0]
    assert from_bigint(stored) == simhash(extract_text(web.pages[judged, "/"]))


@pytest.mark.parametrize("value", [0, 1, 2**63 - 1, 2**63, 2**64 - 1])
def test_simhash_round_trips_through_bigint(conn, value):
    stored = conn.execute("SELECT %s::bigint", (to_bigint(value),)).fetchone()[0]
    assert from_bigint(stored) == value


async def test_robots_disallowed_home_is_blocked(conn, pool, fake_dns):
    web = FakeWeb()
    web.pages["robotseed-coffee.com", "/"] = html_page("Seed.", [("https://walled-coffee.com/", "walled")])
    web.pages["walled-coffee.com", "/robots.txt"] = "User-agent: *\nDisallow: /\n"
    web.pages["walled-coffee.com", "/"] = html_page(roaster_text("Walled"))
    judge = FakeJudge()
    job_id = jobs.create_job(conn, None, ["https://robotseed-coffee.com/"], LOOKING_FOR, BUDGET)

    await crawl(pool, judge, web, [job_id])

    assert domain_row(conn, job_id, "walled-coffee.com")[:2] == ("blocked", "robots")
    assert ("walled-coffee.com", "/") not in web.requests
    assert judge.judged == []


async def test_worker_stops_job_on_pages_budget(conn, pool, fake_dns):
    judge = FakeJudge()
    job_id = await start_with_seed(conn, judge, SEEDS[0], budget=Budget(pages=3, usd=Decimal("1"), minutes=5))

    await crawl(pool, judge, FakeWeb(), [job_id], with_janitor=False)

    assert job_status(conn, job_id) == ("done", "budget_pages")
    assert conn.execute("SELECT pages_fetched FROM jobs WHERE id = %s", (job_id,)).fetchone() == (3,)


async def test_page_budget_is_exact_under_concurrent_loops(conn, _schema_ready, fake_dns):
    """Many loops racing on a small page budget fetch exactly that many pages and lose no URL."""
    web = FakeWeb()
    homes = [f"racer{i}-coffee.com" for i in range(40)]
    web.pages["raceseed-coffee.com", "/"] = html_page(
        "Our friends.", [(f"https://{host}/", host) for host in homes]
    )
    for host in homes:
        web.pages[host, "/"] = html_page(roaster_text(host))

    async def slow(host, path):
        await asyncio.sleep(0.05)

    web.before_response = slow
    judge = FakeJudge()
    budget = Budget(pages=7, usd=Decimal("1"), minutes=5)
    job_id = await start_with_seed(conn, judge, "https://raceseed-coffee.com/", budget=budget)

    with db.pool(_schema_ready, size=40) as wide_pool:
        await crawl(wide_pool, judge, web, [job_id], workers=16, with_janitor=False)

    assert job_status(conn, job_id) == ("done", "budget_pages")
    assert conn.execute(
        "SELECT count(*) FROM events WHERE job_id = %s AND type = 'job_finished'", (job_id,)
    ).fetchone() == (1,)
    assert conn.execute("SELECT pages_fetched FROM jobs WHERE id = %s", (job_id,)).fetchone() == (7,)
    assert conn.execute("SELECT count(*) FROM fetch_log WHERE job_id = %s", (job_id,)).fetchone() == (7,)
    page_requests = [request for request in web.requests if request[1] != "/robots.txt"]
    assert len(page_requests) == 7
    states = conn.execute(
        "SELECT DISTINCT state FROM frontier WHERE job_id = %s", (job_id,)
    ).fetchall()
    assert {state for (state,) in states} <= {"done", "cancelled"}


async def test_refused_reservation_sends_no_request(conn, pool, fake_dns):
    judge = FakeJudge()
    job_id = await start_with_seed(conn, judge, SEEDS[0], budget=Budget(pages=1, usd=Decimal("1"), minutes=5))
    conn.execute("UPDATE jobs SET pages_fetched = 1 WHERE id = %s", (job_id,))
    lease = frontier.lease(conn, "late-worker", lease_seconds=30)
    web = FakeWeb()
    fetcher = web.fetcher()

    async def allow_all(url):
        return True

    fetcher.allowed = allow_all
    crawler = Crawler(pool, fetcher, judge, SETTINGS)
    assert await crawler.process(lease, "late-worker") is False
    await fetcher.aclose()

    assert web.requests == []
    assert conn.execute("SELECT count(*) FROM fetch_log WHERE job_id = %s", (job_id,)).fetchone() == (0,)
    assert conn.execute("SELECT pages_fetched FROM jobs WHERE id = %s", (job_id,)).fetchone() == (1,)
    assert job_status(conn, job_id) == ("done", "budget_pages")
    assert conn.execute("SELECT state, lease_token FROM frontier WHERE id = %s", (lease.id,)).fetchone() == (
        "cancelled",
        None,
    )


async def test_failed_judge_call_is_charged(conn, pool, fake_dns):
    web = FakeWeb()
    web.pages["paidseed-coffee.com", "/"] = html_page("Seed.", [("https://brindle-beans.com/", "Brindle")])
    judge = FakeJudge(fail_usd=Decimal("0.002"))
    job_id = jobs.create_job(conn, None, ["https://paidseed-coffee.com/"], LOOKING_FOR, BUDGET)

    await crawl(pool, judge, web, [job_id])

    assert domain_row(conn, job_id, "brindle-beans.com")[:2] == ("error", "judge_call_failed")
    assert conn.execute("SELECT usd_spent FROM jobs WHERE id = %s", (job_id,)).fetchone()[0] == (
        EXPANSION_USD + Decimal("0.002")
    )


async def test_failed_term_expansion_is_charged(conn):
    class UselessTerms:
        async def tool_call(self, **kwargs):
            return ToolResult({"terms": []}, 0.0007)

    job_id = jobs.create_job(conn, None, SEEDS, LOOKING_FOR, BUDGET)
    assert await jobs.start_job(conn, job_id, UselessTerms(), SETTINGS.daily_cap) is False
    assert job_status(conn, job_id) == ("failed", "term_expansion_failed")
    assert conn.execute("SELECT usd_spent FROM jobs WHERE id = %s", (job_id,)).fetchone()[0] == Decimal("0.0007")


async def test_result_write_retries_after_a_deadlock(conn, pool, fake_dns, monkeypatch):
    """Deadlocks between result transactions are expected; the write is simply retried."""
    record_once = crawl_module._record_once
    deadlocks = []

    def deadlock_first_time(*args):
        if not deadlocks:
            deadlocks.append(True)
            raise crawl_module.psycopg.errors.DeadlockDetected("forced")
        return record_once(*args)

    monkeypatch.setattr(crawl_module, "_record_once", deadlock_first_time)
    job_id = jobs.create_job(conn, None, SEEDS, LOOKING_FOR, BUDGET)

    await crawl(pool, FakeJudge(), FakeWeb(), [job_id])

    assert deadlocks == [True]
    assert {domain: status for domain, (status, _, _) in discovered(conn, job_id).items()} == EXPECTED_VERDICTS
    assert conn.execute(
        "SELECT max(attempts) FROM frontier WHERE job_id = %s", (job_id,)
    ).fetchone() == (1,)


def test_no_curve_events_after_the_job_finished(conn):
    job_id = jobs.create_job(conn, None, SEEDS[:1], LOOKING_FOR, BUDGET)
    conn.execute("UPDATE jobs SET status = 'running', pages_fetched = 49 WHERE id = %s", (job_id,))
    lease = frontier.lease(conn, "w")
    jobs.stop_job(conn, job_id, "stopped", "user")
    with pytest.raises(crawl_module.PageBudgetSpent):
        crawl_module._start_fetch(conn, lease, "w", lease.url)
    assert conn.execute("SELECT count(*) FROM events WHERE type = 'curve'").fetchone() == (0,)


async def test_job_settled_once_its_last_lease_is_done(conn, fake_dns):
    judge = FakeJudge()
    job_id = await start_with_seed(conn, judge, SEEDS[0])
    lease = frontier.lease(conn, "late-worker", lease_seconds=30)
    crawl_module._start_fetch(conn, lease, "late-worker", lease.url)
    jobs.stop_job(conn, job_id, "stopped", "user")

    janitor.sweep(conn, SETTINGS.daily_cap)
    assert settled_events(conn, job_id) == []

    charge(conn, job_id, usd=Decimal("0.001"))
    assert frontier.commit(conn, lease)
    janitor.sweep(conn, SETTINGS.daily_cap)
    janitor.sweep(conn, SETTINGS.daily_cap)

    [settled] = settled_events(conn, job_id)
    assert (settled["pages_fetched"], Decimal(settled["usd_spent"])) == (1, EXPANSION_USD + Decimal("0.001"))
    assert conn.execute("SELECT settled_at IS NOT NULL FROM jobs WHERE id = %s", (job_id,)).fetchone() == (True,)


def settled_events(conn, job_id):
    rows = conn.execute(
        "SELECT payload FROM events WHERE job_id = %s AND type = 'job_settled'", (job_id,)
    ).fetchall()
    return [payload for (payload,) in rows]


async def test_renewal_that_finds_the_lease_gone_abandons_the_work(conn, pool, fake_dns):
    judge = FakeJudge(delay=10)
    job_id = await start_with_seed(conn, judge, SEEDS[0])
    frontier.claim_domain(conn, job_id, "brindle-beans.com", 1, SEEDS[0], "a roaster", 0.5)
    frontier.enqueue(conn, job_id, "https://brindle-beans.com/", "brindle-beans.com", "home", 2.0)
    lease = frontier.lease(conn, "stalled-worker", lease_seconds=1)
    fetcher = FakeWeb().fetcher()
    crawler = Crawler(pool, fetcher, judge, replace(SETTINGS, lease_seconds=1))
    work = asyncio.create_task(crawler.process(lease, "stalled-worker"))
    while not judge.judged:
        await asyncio.sleep(0.01)
    conn.execute("UPDATE frontier SET lease_expires_at = now() - interval '1 second' WHERE id = %s", (lease.id,))
    frontier.reap(conn)

    started = time.monotonic()
    assert await asyncio.wait_for(work, timeout=5) is False
    await fetcher.aclose()

    assert time.monotonic() - started < 2
    assert domain_row(conn, job_id, "brindle-beans.com")[0] == "candidate"
    assert judged_events(conn, job_id) == []


async def test_job_is_not_settled_while_its_start_is_claimed(conn, _schema_ready):
    """A starter still inside its model call may yet charge the job, so the job is not settled."""
    job_id = jobs.create_job(conn, None, SEEDS[:1], LOOKING_FOR, BUDGET)
    jobs.stop_job(conn, job_id, "stopped", "user")
    with db.connect(_schema_ready) as starter:
        starter.execute(
            "SELECT pg_advisory_lock(%s, hashtext(%s))", (janitor.JOB_START_LOCK_NAMESPACE, job_id)
        )
        janitor.sweep(conn, SETTINGS.daily_cap)
        assert settled_events(conn, job_id) == []
    janitor.sweep(conn, SETTINGS.daily_cap)
    assert len(settled_events(conn, job_id)) == 1


async def test_job_stopping_before_the_second_page_still_records_the_home(conn, pool, fake_dns):
    """A lease that already fetched its homepage is judged on it and committed, not dropped."""
    judge = FakeJudge()
    job_id = await start_with_seed(conn, judge, SEEDS[0])
    frontier.claim_domain(conn, job_id, "hushed-coffee.com", 1, SEEDS[0], "a roaster", 0.5)
    frontier.enqueue(conn, job_id, "https://hushed-coffee.com/", "hushed-coffee.com", "home", 2.0)
    conn.execute("UPDATE frontier SET state = 'cancelled' WHERE job_id = %s AND kind = 'seed'", (job_id,))
    lease = frontier.lease(conn, "w", lease_seconds=30)
    web = FakeWeb()
    web.pages["hushed-coffee.com", "/"] = html_page("Coffee.")

    async def stop_after_home(host, path):
        if path == "/":
            await asyncio.to_thread(jobs.stop_job, conn, job_id, "stopped", "user")

    web.before_response = stop_after_home
    fetcher = web.fetcher()
    crawler = Crawler(pool, fetcher, judge, SETTINGS)
    assert await crawler.process(lease, "w") is True
    await fetcher.aclose()

    assert ("hushed-coffee.com", "/about") not in web.requests
    status, reason = domain_row(conn, job_id, "hushed-coffee.com")[:2]
    assert (status, reason) == ("unreadable", "too_little_text")
    assert conn.execute("SELECT state FROM frontier WHERE id = %s", (lease.id,)).fetchone() == ("done",)
    pages = conn.execute("SELECT pages_fetched FROM jobs WHERE id = %s", (job_id,)).fetchone()[0]
    assert conn.execute("SELECT count(*) FROM fetch_log WHERE job_id = %s", (job_id,)).fetchone() == (pages,)
    assert pages == 1


class TextRecordingJudge(FakeJudge):
    """A FakeJudge that also keeps the page text each domain was judged on."""

    def __init__(self):
        super().__init__()
        self.texts = {}

    async def tool_call(self, *, system, prompt, tool, max_tokens):
        match = re.search(r'<page domain="([^"]+)">(.*)</page>', prompt, re.S)
        if match:
            self.texts[match.group(1)] = match.group(2)
        return await super().tool_call(system=system, prompt=prompt, tool=tool, max_tokens=max_tokens)


async def lease_thin_home(conn, judge, domain):
    """A running job whose only queued URL is the homepage of domain, and the lease on it."""
    job_id = await start_with_seed(conn, judge, SEEDS[0])
    frontier.claim_domain(conn, job_id, domain, 1, SEEDS[0], "a roaster", 0.5)
    frontier.enqueue(conn, job_id, f"https://{domain}/", domain, "home", 2.0)
    conn.execute("UPDATE frontier SET state = 'cancelled' WHERE job_id = %s AND kind = 'seed'", (job_id,))
    return job_id, frontier.lease(conn, "w", lease_seconds=30)


THIN_HOME = "Small batch roastery in a garage."
ABOUT_TEXT = (
    "We started roasting in 2019 with a two kilo drum and now sell beans from six farms we buy from "
    "directly, roasted every Tuesday and shipped within the same week to anywhere in the country."
)
assert len(THIN_HOME) < MIN_READABLE_CHARS and len(ABOUT_TEXT) < MIN_READABLE_CHARS
assert len(f"{THIN_HOME} {ABOUT_TEXT}") >= MIN_READABLE_CHARS


async def test_thin_homepage_is_judged_on_its_text_and_the_second_page_together(conn, pool, fake_dns):
    judge = TextRecordingJudge()
    job_id, lease = await lease_thin_home(conn, judge, "garage-roast.com")
    web = FakeWeb()
    web.pages["garage-roast.com", "/"] = html_page(THIN_HOME)
    web.pages["garage-roast.com", "/about"] = html_page(ABOUT_TEXT)
    fetcher = web.fetcher()
    assert await Crawler(pool, fetcher, judge, SETTINGS).process(lease, "w") is True
    await fetcher.aclose()

    assert THIN_HOME in judge.texts["garage-roast.com"] and ABOUT_TEXT in judge.texts["garage-roast.com"]
    assert domain_row(conn, job_id, "garage-roast.com")[0] == "relevant"


@pytest.mark.parametrize("about", ["robots", "budget", "unreadable"])
async def test_second_page_adds_nothing_when_it_cannot_be_read(conn, pool, fake_dns, about):
    judge = FakeJudge()
    job_id, lease = await lease_thin_home(conn, judge, "garage-roast.com")
    web = FakeWeb()
    home = FetchResult("https://garage-roast.com/", "https://garage-roast.com/", 200, html_page(THIN_HOME),
                       THIN_HOME, None, None)
    if about == "robots":
        web.pages["garage-roast.com", "/robots.txt"] = "User-agent: *\nDisallow: /about\n"
    if about == "unreadable":
        web.pages["garage-roast.com", "/about"] = "<html><body><p>Log in</p><input type=\"password\"></body></html>"
    fetcher = web.fetcher()
    crawler = Crawler(pool, fetcher, judge, SETTINGS)
    if about == "budget":
        conn.execute("UPDATE jobs SET pages_fetched = budget_pages WHERE id = %s", (job_id,))
    assert await crawler._second_page_text(lease, "w", home) == THIN_HOME
    await fetcher.aclose()


async def test_stale_lease_cannot_reserve_a_page(conn, pool, fake_dns):
    judge = FakeJudge()
    job_id = await start_with_seed(conn, judge, SEEDS[0], budget=Budget(pages=5, usd=Decimal("1"), minutes=5))
    lease = frontier.lease(conn, "w", lease_seconds=30)
    stale = replace(lease, token=uuid.uuid4())
    web = FakeWeb()
    fetcher = web.fetcher()

    async def allow_all(url):
        return True

    fetcher.allowed = allow_all
    crawler = Crawler(pool, fetcher, judge, SETTINGS)
    assert await crawler.process(stale, "w") is False
    await fetcher.aclose()

    assert web.requests == []
    assert conn.execute("SELECT pages_fetched FROM jobs WHERE id = %s", (job_id,)).fetchone() == (0,)
    assert conn.execute("SELECT count(*) FROM fetch_log WHERE job_id = %s", (job_id,)).fetchone() == (0,)
    assert job_status(conn, job_id) == ("running", None)
    assert conn.execute("SELECT state, lease_token FROM frontier WHERE id = %s", (lease.id,)).fetchone() == (
        "leased",
        lease.token,
    )
