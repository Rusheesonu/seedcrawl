"""Job lifecycle housekeeping, run by every worker process.

Each pass sweeps (reaps expired leases, settles domains whose homepage gave
up, finishes jobs that hit a limit or ran out of work, settles finished jobs)
and starts at most one queued job. An advisory lock lets one sweep run at a
time across the cluster.
"""

import asyncio
import logging
from collections.abc import Callable
from decimal import Decimal

import psycopg
from psycopg_pool import ConnectionPool

from seedcrawl import frontier, jobs
from seedcrawl.budget import stop_job
from seedcrawl.crawl import CrawlSettings, judged_event
from seedcrawl.db import emit_event
from seedcrawl.judge import Verdict
from seedcrawl.llm import ToolCaller

logger = logging.getLogger(__name__)

# First keys of advisory locks, distinct from frontier.HOST_LOCK_NAMESPACE and
# db.EVENTS_LOCK_NAMESPACE.
JANITOR_LOCK_NAMESPACE = 0x5EEDD
JOB_START_LOCK_NAMESPACE = 0x5EEDF
START_CANDIDATES = 20


async def janitor(
    pool: ConnectionPool,
    client: ToolCaller,
    stop_event: asyncio.Event,
    settings: CrawlSettings = CrawlSettings(),
) -> None:
    """Every janitor_interval: sweep (see `sweep`), and start at most one queued job.

    Every worker process runs one. An advisory lock lets one sweep run at a
    time across the cluster. Starting a job waits on a model call, so it runs
    in its own task: a slow call never holds up reaping.
    """
    starter: asyncio.Task | None = None
    try:
        while not stop_event.is_set():
            try:
                await _in_thread(pool, _sweep_if_first, settings.daily_cap)
            except Exception:
                logger.exception("janitor sweep failed")
            if starter is None or starter.done():
                starter = asyncio.create_task(_start_next_job(pool, client, settings.daily_cap))
            await pause(stop_event, settings.janitor_interval)
    finally:
        if starter is not None:
            starter.cancel()
            await asyncio.gather(starter, return_exceptions=True)


async def _in_thread(pool: ConnectionPool, fn: Callable, *args):
    def call():
        with pool.connection() as conn:
            return fn(conn, *args)

    return await asyncio.to_thread(call)


def _sweep_if_first(conn: psycopg.Connection, daily_cap: Decimal) -> None:
    # Session-level lock: if this process dies mid-sweep, Postgres drops the
    # connection and the lock with it.
    if not conn.execute("SELECT pg_try_advisory_lock(%s, 0)", (JANITOR_LOCK_NAMESPACE,)).fetchone()[0]:
        return
    try:
        sweep(conn, daily_cap)
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s, 0)", (JANITOR_LOCK_NAMESPACE,))


def sweep(conn: psycopg.Connection, daily_cap: Decimal) -> None:
    """Reap expired leases, settle domains whose homepage gave up, finish running
    jobs that hit a limit or ran out of work, and settle finished jobs.

    The emptiness check is safe without locks: new frontier rows only come
    from a result transaction that also marks a leased row done, so a job
    with no queued or leased rows can never gain any.
    """
    reaped = frontier.reap(conn)
    if reaped:
        logger.info("reaped %d expired leases", reaped)
    settled = settle_failed_homes(conn)
    if settled:
        logger.warning("%d domains ran out of homepage attempts", settled)
    rows = conn.execute(
        """
        SELECT j.id, EXISTS (
            SELECT 1 FROM frontier f WHERE f.job_id = j.id AND f.state IN ('queued', 'leased')
        )
        FROM jobs j WHERE j.status = 'running'
        """
    ).fetchall()
    for job_id, has_work in rows:
        if not jobs.stop_if_over_budget(conn, job_id, daily_cap) and not has_work:
            stop_job(conn, job_id, "done", "frontier_empty")
    _settle_finished_jobs(conn)


def _settle_finished_jobs(conn: psycopg.Connection) -> None:
    """Emit job_settled, once, for each finished job with no lease left in flight.

    Leases still running when a job finishes go on to charge pages and
    spend, so job_finished cannot carry final numbers. job_settled can: no
    lease means no more page or judge charges. A start claim still held means
    a term expansion may still be charged, so that job waits too.
    """
    with conn.transaction():
        rows = conn.execute(
            """
            UPDATE jobs j SET settled_at = now()
            WHERE j.status IN ('done', 'stopped', 'failed') AND j.settled_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM frontier f WHERE f.job_id = j.id AND f.state = 'leased')
              AND NOT EXISTS (
                  SELECT 1 FROM pg_locks l
                  WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 2
                    AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
                    AND l.classid = %s::oid AND l.objid = hashtext(j.id)::oid
              )
            RETURNING j.id, j.pages_fetched, j.usd_spent
            """,
            (JOB_START_LOCK_NAMESPACE,),
        ).fetchall()
        for job_id, pages_fetched, usd_spent in rows:
            emit_event(conn, job_id, "job_settled", {"pages_fetched": pages_fetched, "usd_spent": str(usd_spent)})


def settle_failed_homes(conn: psycopg.Connection) -> int:
    """Give an error verdict to candidates whose homepage row ran out of attempts.

    Each lease counts as an attempt, so a homepage whose workers keep dying
    ends up failed in the frontier; its domain must not stay a candidate in a
    finished job. Returns how many domains were settled.
    """
    verdict = Verdict("error", 1.0, False, "attempts_exhausted", 0.0)
    with conn.transaction():
        rows = conn.execute(
            """
            UPDATE domains d
            SET status = %s, confidence = %s, is_list = %s, reason = %s, judged_at = now()
            FROM frontier f
            WHERE f.job_id = d.job_id AND f.domain = d.domain AND f.kind = 'home'
              AND f.state = 'failed' AND d.status = 'candidate'
            RETURNING d.job_id, d.domain, d.found_from, d.hops
            """,
            (verdict.status, verdict.confidence, verdict.is_list, verdict.reason),
        ).fetchall()
        for job_id, domain, found_from, hops in rows:
            emit_event(conn, job_id, "domain_judged", judged_event(domain, verdict, found_from, hops))
    return len(rows)


async def _start_next_job(pool: ConnectionPool, client: ToolCaller, daily_cap: Decimal) -> None:
    """Start the oldest queued job that no other process is starting.

    The claim is a session advisory lock per job rather than a row lock, so
    no transaction stays open across the model call and a stop request for
    the job is never kept waiting on it.
    """
    try:
        conn = await asyncio.to_thread(pool.getconn)
        try:
            job_id = await asyncio.to_thread(_claim_queued_job, conn)
            if job_id is None:
                return
            try:
                await jobs.start_job(conn, job_id, client, daily_cap)
            finally:
                await asyncio.to_thread(_release_job_claim, conn, job_id)
        finally:
            await asyncio.to_thread(pool.putconn, conn)
    except Exception:
        logger.exception("starting a queued job failed")


def _claim_queued_job(conn: psycopg.Connection) -> str | None:
    rows = conn.execute(
        "SELECT id FROM jobs WHERE status = 'queued' ORDER BY created_at LIMIT %s", (START_CANDIDATES,)
    ).fetchall()
    for (job_id,) in rows:
        claimed = conn.execute(
            "SELECT pg_try_advisory_lock(%s, hashtext(%s))", (JOB_START_LOCK_NAMESPACE, job_id)
        ).fetchone()[0]
        if claimed:
            return job_id
    return None


def _release_job_claim(conn: psycopg.Connection, job_id: str) -> None:
    conn.execute("SELECT pg_advisory_unlock(%s, hashtext(%s))", (JOB_START_LOCK_NAMESPACE, job_id))


async def pause(stop_event: asyncio.Event, seconds: float) -> None:
    """Sleep, but wake as soon as a shutdown is requested."""
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
    except TimeoutError:
        pass
