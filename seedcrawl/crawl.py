"""Processing one leased frontier URL: fetch, judge and record the result.

A worker can be killed or stalled at any point, so each lease runs in three
phases:

1. Network work (DNS and robots checks, page fetches, the judge call) happens
   outside any database transaction. Every page fetch is reserved against the
   job's page budget and logged in fetch_log before the request goes out, so a
   worker killed mid-fetch still leaves a trace and its page is still counted,
   and the budget is never overshot. A refused reservation sends nothing. A
   lease that has fetched nothing yet is then cancelled (and the job stopped
   on budget_pages); one that already fetched its homepage judges that page
   alone and commits as usual.
2. The judge's cost is charged in its own small transaction as soon as the
   call returns. Spend is reported even if the result is then dropped.
3. One transaction records everything the lease found and marks it done with
   `frontier.commit`. If the lease was fenced out, that transaction is rolled
   back whole, so a stale worker never writes a result.

While phases 1 and 2 run, the lease (and with it the hold on the host) is
renewed every lease_seconds / 3, so a slow fetch or a slow model call does not
let the janitor hand the URL, or the host, to another worker. A renewal that
finds the lease gone means we were fenced out, and the work is cancelled.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import Decimal
from urllib.parse import urljoin, urlsplit

import psycopg
from psycopg_pool import ConnectionPool

from seedcrawl import budget, frontier, jobs
from seedcrawl.config import HOST_DELAY_SECONDS, MAX_HOPS, MAX_PAGES_PER_DOMAIN
from seedcrawl.db import emit_event
from seedcrawl.extract import OutLink, external_links, near_duplicate, peer_pages, simhash
from seedcrawl.fetch import FetchResult, Fetcher
from seedcrawl.frontier import Lease
from seedcrawl.judge import MIN_READABLE_CHARS, Verdict, judge, rule_verdict
from seedcrawl.llm import ToolCaller
from seedcrawl.netguard import DnsFailure, UnsafeHost, vet
from seedcrawl.priority import expand_priority, priority, text_match

logger = logging.getLogger(__name__)

CURVE_EVERY_PAGES = 50
SIMHASH_MIN_WORDS = 100
RESULT_WRITE_ATTEMPTS = 3
DNS_TIMEOUT_SECONDS = 10.0
# An extra page of a known domain gets no anchor credit: on tuning_scisoftware,
# such pages mostly linked to domains already found, and list sites' extra
# pages found no new relevant domain at all (bench/results/tuning/README.md).
PEER_PAGE_MATCH = 0.0
_UINT64 = (1 << 64) - 1


@dataclass(frozen=True)
class CrawlSettings:
    host_delay: float = HOST_DELAY_SECONDS
    lease_seconds: int = 60
    daily_cap: Decimal = Decimal("10.00")
    idle_sleep: tuple[float, float] = (0.2, 0.5)
    janitor_interval: float = 1.0
    # Hard ceiling on one lease's network work, renewals included.
    max_lease_seconds: float = 300.0


@dataclass(frozen=True)
class Source:
    """The job, and the leased URL's domain as the lease found it."""

    looking_for: str
    terms: list[str]
    status: str
    confidence: float
    is_list: bool
    hops: int

    def expandable(self) -> bool:
        """Only pages of relevant or list domains have their links followed."""
        return (self.status == "relevant" or self.is_list) and self.hops < MAX_HOPS


class PageBudgetSpent(Exception):
    """The job had no page left in its budget (or had stopped); nothing was sent."""


class LeaseFenced(Exception):
    """The lease was no longer current when a page was reserved; nothing was sent."""


@dataclass
class Outcome:
    """What the network phase of one lease produced."""

    usd: Decimal = Decimal("0")
    verdict: Verdict | None = None
    simhash: int | None = None
    links: list[OutLink] = field(default_factory=list)
    peers: list[str] = field(default_factory=list)

    def read_links(self, page: FetchResult) -> None:
        if page.html is not None and page.status < 400:
            self.links = external_links(page.html, page.final_url)
            self.peers = peer_pages(page.html, page.final_url)


class Crawler:
    def __init__(
        self, pool: ConnectionPool, fetcher: Fetcher, client: ToolCaller, settings: CrawlSettings
    ):
        self.pool = pool
        self.fetcher = fetcher
        self.client = client
        self.settings = settings

    async def lease(self, worker_id: str) -> Lease | None:
        return await self._db(frontier.lease, worker_id, self.settings.lease_seconds)

    async def give_back(self, lease: Lease, error: str) -> None:
        await self._db(frontier.fail, lease, error, self.settings.host_delay)

    async def process(self, lease: Lease, worker_id: str) -> bool:
        """Do the lease's work, keeping the lease alive, then record it.

        Returns False when nothing was recorded: the lease was fenced out
        (before or during the result write), or the work ran past
        max_lease_seconds and the URL was given back to the frontier.
        """
        work = asyncio.create_task(self._work(lease, worker_id))
        keeper = asyncio.create_task(self._keep_lease(lease, work))
        try:
            done, _ = await asyncio.wait({work}, timeout=self.settings.max_lease_seconds)
        finally:
            keeper.cancel()
            work.cancel()
            await asyncio.gather(keeper, work, return_exceptions=True)
        if not done:
            logger.warning("%s ran past %ss, giving it back", lease.url, self.settings.max_lease_seconds)
            await self.give_back(lease, "lease_time_ceiling")
            return False
        if work.cancelled():
            logger.info("lost the lease on %s mid-work, dropping it", lease.url)
            return False
        if isinstance(work.exception(), LeaseFenced):
            logger.info("lease on %s was fenced out before its fetch, dropping it", lease.url)
            return False
        if isinstance(work.exception(), PageBudgetSpent):
            # Nothing was fetched for this lease. Once the job has stopped,
            # fail() cancels the row, so the URL is neither lost nor failed.
            logger.info("no page left in the budget for %s, cancelling it", lease.url)
            await self._db(jobs.stop_if_over_budget, lease.job_id, self.settings.daily_cap)
            await self.give_back(lease, "page_budget_spent")
            return False
        source, outcome = work.result()
        return await self._record(lease, source, outcome)

    async def _work(self, lease: Lease, worker_id: str) -> tuple[Source, Outcome]:
        source = await self._db(_load_source, lease)
        if lease.kind == "home":
            return source, await self._visit_home(lease, worker_id, source)
        return source, await self._visit_page(lease, worker_id)

    async def _keep_lease(self, lease: Lease, work: asyncio.Task) -> None:
        while True:
            await asyncio.sleep(self.settings.lease_seconds / 3)
            try:
                renewed = await self._db(frontier.renew, lease, self.settings.lease_seconds)
            except Exception:
                logger.exception("could not renew the lease on %s; will retry", lease.url)
                continue
            if not renewed:
                work.cancel()
                return

    async def _record(self, lease: Lease, source: Source, outcome: Outcome) -> bool:
        committed = await self._db(record_result, lease, source, outcome, self.settings.host_delay)
        if committed:
            await self._db(jobs.stop_if_over_budget, lease.job_id, self.settings.daily_cap)
        else:
            logger.info("lease on %s was fenced out, result dropped", lease.url)
        return committed

    async def _visit_page(self, lease: Lease, worker_id: str) -> Outcome:
        """A seed or expand page: fetch it and collect its links."""
        outcome = Outcome()
        if await self.fetcher.allowed(lease.url):
            outcome.read_links(await self._fetch(lease, worker_id, lease.url))
        return outcome

    async def _visit_home(self, lease: Lease, worker_id: str, source: Source) -> Outcome:
        """A newly found domain's homepage: fetch it, judge the domain, collect its links."""
        outcome = Outcome(verdict=await self._unreachable_verdict(lease))
        if outcome.verdict is not None:
            return outcome
        home = await self._fetch(lease, worker_id, lease.url)
        outcome.verdict = rule_verdict(home)
        if outcome.verdict is None:
            text = home.text
            if len(text) < MIN_READABLE_CHARS:
                text = await self._second_page_text(lease, worker_id, home)
            outcome.verdict, outcome.simhash = await self._judge_text(lease, source, text)
            outcome.usd = Decimal(str(outcome.verdict.usd))
            await self._db(charge, lease.job_id, outcome.usd)
            outcome.read_links(home)
        return outcome

    async def _unreachable_verdict(self, lease: Lease) -> Verdict | None:
        """Settle hosts we must not or cannot fetch before asking for robots.txt.

        Without this a private address or a dead name would read as "robots",
        because robots.txt cannot be fetched from it either.
        """
        host = urlsplit(lease.url).hostname
        try:
            await asyncio.wait_for(vet(host), DNS_TIMEOUT_SECONDS)
        except UnsafeHost:
            return Verdict("blocked", 1.0, False, "unsafe_host", 0.0)
        except DnsFailure:
            return Verdict("error", 1.0, False, "dns_failed", 0.0)
        except TimeoutError:
            return Verdict("error", 1.0, False, "dns_timeout", 0.0)
        if not await self.fetcher.allowed(lease.url):
            return Verdict("blocked", 1.0, False, "robots", 0.0)
        return None

    async def _second_page_text(self, lease: Lease, worker_id: str, home: FetchResult) -> str:
        """The homepage's text with one more page's text after it (for a near-empty homepage, often a JS-only site).

        The host is still held by this lease, so waiting out the politeness
        delay keeps us at one request per host at a time. When the second page
        cannot be used (robots.txt disallows it, the job has no page left for
        it, or it is not readable), the homepage text is returned alone: the
        homepage is paid for, so its lease still finishes.
        """
        peers = peer_pages(home.html or "", home.final_url, limit=1)
        url = peers[0] if peers else urljoin(lease.url, "/about")
        if not await self.fetcher.allowed(url):
            return home.text
        await asyncio.sleep(self.settings.host_delay)
        try:
            page = await self._fetch(lease, worker_id, url)
        except PageBudgetSpent:
            return home.text
        if rule_verdict(page) is not None:
            return home.text
        return f"{home.text} {page.text}".strip()

    async def _judge_text(self, lease: Lease, source: Source, text: str) -> tuple[Verdict, int | None]:
        fingerprint = simhash(text) if len(text.split()) >= SIMHASH_MIN_WORDS else None
        if fingerprint is not None:
            twin = await self._db(_near_duplicate_domain, lease.job_id, fingerprint)
            if twin is not None:
                return Verdict("irrelevant", 1.0, False, f"near_duplicate:{twin}", 0.0), fingerprint
        return await judge(source.looking_for, lease.domain, text, self.client), fingerprint

    async def _fetch(self, lease: Lease, worker_id: str, url: str) -> FetchResult:
        log_id = await self._db(_start_fetch, lease, worker_id, url)
        page = await self.fetcher.fetch(url)
        await self._db(_log_fetch_status, log_id, page.status)
        return page

    async def _db(self, fn: Callable, *args):
        """Run a synchronous database function on a pooled connection in a thread."""

        def call():
            with self.pool.connection() as conn:
                return fn(conn, *args)

        return await asyncio.to_thread(call)


def _load_source(conn: psycopg.Connection, lease: Lease) -> Source:
    row = conn.execute(
        """
        SELECT j.looking_for, j.terms, d.status, d.confidence, d.is_list, d.hops
        FROM jobs j JOIN domains d ON d.job_id = j.id AND d.domain = %s
        WHERE j.id = %s
        """,
        (lease.domain, lease.job_id),
    ).fetchone()
    if row is None:
        raise LookupError(f"no domain row for {lease.domain} in job {lease.job_id}")
    looking_for, terms, status, confidence, is_list, hops = row
    return Source(looking_for, terms or [], status, confidence or 0.0, bool(is_list), hops)


def _start_fetch(conn: psycopg.Connection, lease: Lease, worker_id: str, url: str) -> int:
    """Reserve the page and log the request before it goes out. Returns the fetch_log id.

    Raises LeaseFenced if the lease is no longer current, and PageBudgetSpent
    if the job is not running or has no page left; either way nothing is
    logged and the request must not be sent. The reservation that takes the
    job to its page budget stops the job; if that stop fails, the page is
    still paid for and fetched, and the next refused reservation or the
    janitor stops the job.
    """
    with conn.transaction():
        reserved = budget.reserve_page(conn, lease.job_id, lease.id, lease.token)
        if reserved is None:
            current = conn.execute(
                "SELECT 1 FROM frontier WHERE id = %s AND lease_token = %s AND state = 'leased'",
                (lease.id, lease.token),
            ).fetchone()
            raise PageBudgetSpent(url) if current else LeaseFenced(url)
        pages_fetched, budget_pages = reserved
        log_id = conn.execute(
            """
            INSERT INTO fetch_log (job_id, url, worker_id, lease_token, started_at)
            VALUES (%s, %s, %s, %s, now())
            RETURNING id
            """,
            (lease.job_id, url, worker_id, lease.token),
        ).fetchone()[0]
        # The reservation holds the job row lock until this commits, so each
        # multiple of 50 is crossed by exactly one reservation.
        if pages_fetched % CURVE_EVERY_PAGES == 0:
            relevant = conn.execute(
                "SELECT count(*) FROM domains WHERE job_id = %s AND status = 'relevant' AND hops >= 1",
                (lease.job_id,),
            ).fetchone()[0]
            emit_event(conn, lease.job_id, "curve", {"pages": pages_fetched, "relevant": relevant})
    if pages_fetched >= budget_pages:
        try:
            budget.stop_job(conn, lease.job_id, "done", "budget_pages")
        except psycopg.Error:
            logger.exception("could not stop job %s on its page budget", lease.job_id)
    return log_id


def _log_fetch_status(conn: psycopg.Connection, log_id: int, status: int) -> None:
    conn.execute("UPDATE fetch_log SET status_code = %s WHERE id = %s", (status, log_id))


def _near_duplicate_domain(conn: psycopg.Connection, job_id: str, fingerprint: int) -> str | None:
    rows = conn.execute(
        "SELECT domain, simhash FROM domains WHERE job_id = %s AND simhash IS NOT NULL", (job_id,)
    ).fetchall()
    return next((domain for domain, stored in rows if near_duplicate(from_bigint(stored), fingerprint)), None)


def to_bigint(fingerprint: int) -> int:
    """The same 64 bits as a signed value, which is what a Postgres bigint holds."""
    return fingerprint - (1 << 64) if fingerprint >= 1 << 63 else fingerprint


def from_bigint(stored: int) -> int:
    return stored & _UINT64


def charge(conn: psycopg.Connection, job_id: str, usd: Decimal) -> None:
    """Charge spend to a job and to today's global spend, together.

    Pages are not charged here: each is reserved by `_start_fetch` before its
    request. A finished job still gets charged for work in flight.
    """
    if usd == 0:
        return
    with conn.transaction():
        budget.charge(conn, job_id, usd=usd)


def record_result(
    conn: psycopg.Connection, lease: Lease, source: Source, outcome: Outcome, host_delay: float
) -> bool:
    """Write the lease's result and mark it done, all or nothing. False if fenced out.

    Deadlocks are an expected path here, not a bug: two results that touch
    the same domains (claims, inlink bumps) in a different order can deadlock,
    and Postgres aborts one of them. Links are handled in domain order to make
    that rare. The network work is already done, so the aborted result is
    simply written again.
    """
    for _ in range(RESULT_WRITE_ATTEMPTS - 1):
        try:
            return _record_once(conn, lease, source, outcome, host_delay)
        except psycopg.errors.DeadlockDetected:
            logger.info("deadlock recording %s, retrying", lease.url)
    return _record_once(conn, lease, source, outcome, host_delay)


def _record_once(
    conn: psycopg.Connection, lease: Lease, source: Source, outcome: Outcome, host_delay: float
) -> bool:
    with conn.transaction() as tx:
        # FOR SHARE orders this result against stop_job and charges, which
        # update the job row: a concurrent stop_job waits for this commit and
        # then cancels anything enqueued here, and once the job has stopped
        # nothing new is enqueued at all. Results that emit events are also
        # serialised per job by the events lock (db.emit_event), taken last.
        running = conn.execute(
            "SELECT status = 'running' FROM jobs WHERE id = %s FOR SHARE", (lease.job_id,)
        ).fetchone()[0]
        if not frontier.commit(conn, lease, host_delay):
            raise psycopg.Rollback(tx)
        judged = None
        if outcome.verdict is not None:
            judged = _save_verdict(conn, lease, outcome)
            verdict = outcome.verdict
            source = replace(source, status=verdict.status, confidence=verdict.confidence, is_list=verdict.is_list)
        if running and source.expandable():
            _follow_links(conn, lease, source, outcome.links)
            _enqueue_peers(conn, lease, source, outcome.peers)
        conn.execute("UPDATE fetch_log SET committed = true WHERE lease_token = %s", (lease.token,))
        if judged is not None:
            emit_event(conn, lease.job_id, "domain_judged", judged)
        return True
    return False


def _save_verdict(conn: psycopg.Connection, lease: Lease, outcome: Outcome) -> dict:
    """Store the domain's verdict; return the domain_judged event to emit."""
    verdict = outcome.verdict
    stored_simhash = None if outcome.simhash is None else to_bigint(outcome.simhash)
    found_from, hops = conn.execute(
        """
        UPDATE domains
        SET status = %s, confidence = %s, is_list = %s, reason = %s, simhash = %s, judged_at = now()
        WHERE job_id = %s AND domain = %s
        RETURNING found_from, hops
        """,
        (verdict.status, verdict.confidence, verdict.is_list, verdict.reason, stored_simhash,
         lease.job_id, lease.domain),
    ).fetchone()
    return judged_event(lease.domain, verdict, found_from, hops)


def judged_event(domain: str, verdict: Verdict, found_from: str | None, hops: int) -> dict:
    return {
        "domain": domain,
        "status": verdict.status,
        "confidence": verdict.confidence,
        "reason": verdict.reason,
        "found_from": found_from,
        "hops": hops,
        "is_list": verdict.is_list,
    }


def _follow_links(conn: psycopg.Connection, lease: Lease, source: Source, links: list[OutLink]) -> None:
    """Claim each newly seen domain and queue its homepage; credit relevant inlinks.

    Links are handled in domain order so concurrent results lock domains in
    the same order. Two workers finding one domain at once both reach
    claim_domain; the primary key lets exactly one of them insert it, so the
    domain gets one row, one home URL and one judge call.
    """
    hops = source.hops + 1
    for link in sorted(links, key=lambda link: link.domain):
        anchor_match = text_match(source.terms, f"{link.anchor} {link.context}")
        home_priority = priority(anchor_match, source.confidence, 0, hops)
        evidence = link.context or link.anchor
        if frontier.claim_domain(conn, lease.job_id, link.domain, hops, lease.url, evidence, home_priority):
            frontier.enqueue(conn, lease.job_id, _home_url(link.url), link.domain, "home", home_priority)
        if source.status == "relevant":
            _count_relevant_inlink(conn, lease.job_id, lease.domain, link.domain)


def _count_relevant_inlink(conn: psycopg.Connection, job_id: str, src: str, dst: str) -> None:
    """Count each relevant linking domain once, however many of its pages link."""
    inserted = conn.execute(
        "INSERT INTO links (job_id, src_domain, dst_domain) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
        (job_id, src, dst),
    ).rowcount
    if inserted:
        frontier.add_relevant_inlink(conn, job_id, dst)


def _enqueue_peers(conn: psycopg.Connection, lease: Lease, source: Source, peers: list[str]) -> None:
    """Queue the domain's list-like pages, up to the per-domain page cap.

    Each page is scored by `expand_priority`, so a known site's extra pages
    rank below fresh candidate domains.

    Leases of one domain never overlap (the frontier holds the host), so this
    count cannot race with another enqueue for the same domain.
    """
    used = conn.execute(
        "SELECT count(*) FROM frontier WHERE job_id = %s AND domain = %s", (lease.job_id, lease.domain)
    ).fetchone()[0]
    peer_priority = priority(PEER_PAGE_MATCH, source.confidence, 0, source.hops)
    queued = used
    for url in peers[: max(0, MAX_PAGES_PER_DOMAIN - used)]:
        score = expand_priority(peer_priority, queued)
        if frontier.enqueue(conn, lease.job_id, url, lease.domain, "expand", score):
            queued += 1


def _home_url(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}/"
