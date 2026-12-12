"""End-to-end crawls of a fake web with real Postgres, a fake judge and real worker loops.

The web lives in tests/fixtures/web/<host>/<file>: "/" serves index.html,
"/name" serves name.html, and a path with an extension serves that file.
Anything else is a 404. Hostnames resolve to one public address, except the
ones listed below.
"""

import asyncio
import re
import time
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from seedcrawl import db, frontier, jobs, netguard, worker
from seedcrawl.crawl import Crawler, CrawlSettings, charge
from seedcrawl.fetch import Fetcher
from seedcrawl.jobs import Budget, JobRejected
from seedcrawl.llm import ToolResult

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
    """Expands to fixed terms; calls a page relevant when its text has the marker word."""

    def __init__(self):
        self.judged = []

    async def tool_call(self, *, system, prompt, tool, max_tokens):
        if tool["name"] == "report_terms":
            return ToolResult({"terms": TERMS}, float(EXPANSION_USD))
        domain, text = re.search(r'<page domain="([^"]+)">(.*)</page>', prompt, re.S).groups()
        self.judged.append(domain)
        relevant = MARKER in text.lower()
        verdict = {
            "relevant": relevant,
            "confidence": 0.9 if relevant else 0.1,
            "is_list_of_such_sites": False,
            "reason": "Roasts and sells coffee." if relevant else "Not a coffee roaster.",
        }
        return ToolResult(verdict, float(JUDGE_USD))


class FakeWeb:
    def __init__(self):
        self.requests = []
        self.before_response = None

    async def handle(self, request):
        host, path = request.headers["host"], request.url.path
        self.requests.append((host, path))
        if self.before_response is not None:
            await self.before_response(host, path)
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


async def crawl(pool, judge, web, job_ids, workers=2, timeout=15.0):
    """Run real worker loops and a janitor until every job has finished."""
    fetcher = web.fetcher()
    stop = asyncio.Event()
    tasks = [
        asyncio.create_task(worker.run(f"w{i}", pool, judge, stop, fetcher=fetcher, settings=SETTINGS))
        for i in range(workers)
    ]
    tasks.append(asyncio.create_task(worker.janitor(pool, judge, stop, SETTINGS)))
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
    assert await jobs.start_job(conn, job_id, judge)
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
    charge(conn, job_id, pages=49, usd=Decimal("0"))
    charge(conn, job_id, pages=2, usd=Decimal("0"))
    charge(conn, job_id, pages=1, usd=Decimal("0"))
    curves = conn.execute(
        "SELECT payload FROM events WHERE job_id = %s AND type = 'curve'", (job_id,)
    ).fetchall()
    assert curves == [({"pages": 51, "relevant": 0},)]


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
    assert await jobs.start_job(conn, job_id, judge)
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
    assert await jobs.start_job(conn, job_id, judge)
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
