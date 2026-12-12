"""Crawl workers: the lease loop, the janitor and the command line.

    python -m seedcrawl.worker --workers N [--concurrency C] [--chaos] [--chaos-interval S]

The parent process supervises N worker processes and restarts any that die.
Each worker process runs C lease loops and one janitor task. Workers keep no
state of their own: everything lives in Postgres, so any process can be
killed at any moment. With --chaos the supervisor SIGKILLs a random worker
process every S seconds to show that this holds.
"""

import argparse
import asyncio
import logging
import multiprocessing
import os
import random
import signal
import socket
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal

import psycopg
from psycopg_pool import ConnectionPool

from seedcrawl import db, frontier, jobs
from seedcrawl.budget import stop_job
from seedcrawl.config import Settings
from seedcrawl.crawl import Crawler, CrawlSettings, settle_failed_homes
from seedcrawl.db import emit_event
from seedcrawl.fetch import Fetcher
from seedcrawl.llm import Client, ToolCaller

logger = logging.getLogger(__name__)

# First keys of advisory locks, distinct from frontier.HOST_LOCK_NAMESPACE and
# db.EVENTS_LOCK_NAMESPACE.
JANITOR_LOCK_NAMESPACE = 0x5EEDD
JOB_START_LOCK_NAMESPACE = 0x5EEDF
START_CANDIDATES = 20
IO_THREADS_SPARE = 4
QUICK_EXIT_SECONDS = 1.0
RESTART_BACKOFF_MIN_SECONDS = 0.25
RESTART_BACKOFF_MAX_SECONDS = 5.0
DEFAULT_CONCURRENCY = 8
DEFAULT_CHAOS_INTERVAL_SECONDS = 20.0
SHUTDOWN_GRACE_SECONDS = 30.0
SUPERVISOR_TICK_SECONDS = 0.2


async def run(
    worker_id: str,
    pool: ConnectionPool,
    client: ToolCaller,
    stop_event: asyncio.Event,
    *,
    fetcher: Fetcher,
    settings: CrawlSettings = CrawlSettings(),
) -> None:
    """Lease and process URLs one at a time until stop_event is set."""
    crawler = Crawler(pool, fetcher, client, settings)
    while not stop_event.is_set():
        if not await _work_one(crawler, worker_id):
            await _pause(stop_event, random.uniform(*settings.idle_sleep))


async def _work_one(crawler: Crawler, worker_id: str) -> bool:
    """Process one lease. False when nothing could be leased.

    Errors are logged and never end the loop. A lease that failed is given
    back to the frontier, which retries it up to its attempt limit.
    """
    try:
        lease = await crawler.lease(worker_id)
    except Exception:
        logger.exception("leasing failed")
        return False
    if lease is None:
        return False
    try:
        await crawler.process(lease, worker_id)
    except Exception as exc:
        logger.exception("processing %s failed", lease.url)
        try:
            await crawler.give_back(lease, repr(exc))
        except Exception:
            logger.exception("could not give back %s; its lease will expire", lease.url)
    return True


async def _pause(stop_event: asyncio.Event, seconds: float) -> None:
    """Sleep, but wake as soon as a shutdown is requested."""
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
    except TimeoutError:
        pass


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
            await _pause(stop_event, settings.janitor_interval)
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
    lease means no more charges.
    """
    with conn.transaction():
        rows = conn.execute(
            """
            UPDATE jobs j SET settled_at = now()
            WHERE j.status IN ('done', 'stopped', 'failed') AND j.settled_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM frontier f WHERE f.job_id = j.id AND f.state = 'leased')
            RETURNING j.id, j.pages_fetched, j.usd_spent
            """
        ).fetchall()
        for job_id, pages_fetched, usd_spent in rows:
            emit_event(conn, job_id, "job_settled", {"pages_fetched": pages_fetched, "usd_spent": str(usd_spent)})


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


async def serve(
    pool: ConnectionPool,
    fetcher: Fetcher,
    client: ToolCaller,
    concurrency: int,
    settings: CrawlSettings,
    stop_event: asyncio.Event,
) -> None:
    """Run one worker process's lease loops and janitor until stop_event is set.

    Each loop then finishes its current lease. Loops still busy after the
    grace period are cancelled; their leases expire and are reaped.
    """
    prefix = f"{socket.gethostname()}-{os.getpid()}"
    tasks = [
        asyncio.create_task(run(f"{prefix}-{i}", pool, client, stop_event, fetcher=fetcher, settings=settings))
        for i in range(concurrency)
    ]
    tasks.append(asyncio.create_task(janitor(pool, client, stop_event, settings)))
    await stop_event.wait()
    _, unfinished = await asyncio.wait(tasks, timeout=SHUTDOWN_GRACE_SECONDS)
    for task in unfinished:
        task.cancel()
    await asyncio.gather(*unfinished, return_exceptions=True)


def stop_on_signals() -> asyncio.Event:
    """An event set by SIGTERM or SIGINT. Call first thing, before anything slow."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    return stop


def use_io_threads(concurrency: int) -> None:
    """Give this process's database and DNS calls their own thread pool.

    Every lease loop and its lease renewals run blocking calls in threads;
    sizing the pool to the loops keeps a renewal from queueing behind
    unrelated work until its lease has expired.
    """
    executor = ThreadPoolExecutor(max_workers=concurrency + IO_THREADS_SPARE, thread_name_prefix="seedcrawl-io")
    asyncio.get_running_loop().set_default_executor(executor)


def worker_process(concurrency: int) -> None:
    """Entry point of one worker process, built from Settings (.env and environment)."""
    configure_logging()
    asyncio.run(_serve_with_settings(Settings(), concurrency))


async def _serve_with_settings(settings: Settings, concurrency: int) -> None:
    stop = stop_on_signals()
    use_io_threads(concurrency)
    crawl_settings = CrawlSettings(daily_cap=settings.daily_usd_cap)
    fetcher = Fetcher(settings.user_agent)
    client = Client(settings.anthropic_api_key)
    try:
        with db.pool(settings.database_url, size=concurrency + IO_THREADS_SPARE) as pool:
            await serve(pool, fetcher, client, concurrency, crawl_settings, stop)
    finally:
        await fetcher.aclose()
        await client.aclose()


@dataclass
class _Slot:
    process: multiprocessing.Process
    started: float
    backoff: float = 0.0
    restart_at: float | None = None


def supervise(
    workers: int,
    target: Callable[..., None],
    args: tuple = (),
    chaos_interval: float | None = None,
) -> None:
    """Keep `workers` processes running `target(*args)` until SIGTERM or SIGINT.

    A process that exits is restarted; one that dies within a second of
    starting is restarted after a growing delay, up to 5 s, so a broken setup
    does not spin. With chaos_interval set, a random live process is SIGKILLed
    that often and then restarted like any other.
    """
    stopping = False

    def request_stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    context = multiprocessing.get_context("spawn")

    def start() -> multiprocessing.Process:
        process = context.Process(target=target, args=args, daemon=False)
        process.start()
        logger.info("started worker process %d", process.pid)
        return process

    slots = [_Slot(start(), time.monotonic()) for _ in range(workers)]
    next_kill = time.monotonic() + chaos_interval if chaos_interval else None
    while not stopping:
        now = time.monotonic()
        for slot in slots:
            _restart_if_dead(slot, start, now)
        if next_kill is not None and now >= next_kill:
            _chaos_kill([slot.process for slot in slots if slot.process.is_alive()])
            next_kill += chaos_interval
        time.sleep(SUPERVISOR_TICK_SECONDS)
    _stop_all([slot.process for slot in slots])


def _restart_if_dead(slot: _Slot, start: Callable[[], multiprocessing.Process], now: float) -> None:
    if slot.restart_at is None and not slot.process.is_alive():
        died_young = now - slot.started < QUICK_EXIT_SECONDS
        if died_young:
            slot.backoff = min(max(2 * slot.backoff, RESTART_BACKOFF_MIN_SECONDS), RESTART_BACKOFF_MAX_SECONDS)
        else:
            slot.backoff = 0.0
        logger.warning(
            "worker process %d exited with code %s, restarting in %.2fs",
            slot.process.pid, slot.process.exitcode, slot.backoff,
        )
        slot.restart_at = now + slot.backoff
    if slot.restart_at is not None and now >= slot.restart_at:
        slot.process, slot.started, slot.restart_at = start(), now, None


def _chaos_kill(alive: list[multiprocessing.Process]) -> None:
    if alive:
        victim = random.choice(alive)
        os.kill(victim.pid, signal.SIGKILL)
        logger.warning("chaos: sent SIGKILL to worker process %d", victim.pid)


def _stop_all(processes: list[multiprocessing.Process]) -> None:
    for process in processes:
        if process.is_alive():
            process.terminate()
    deadline = time.monotonic() + SHUTDOWN_GRACE_SECONDS + 5
    for process in processes:
        process.join(max(0.0, deadline - time.monotonic()))
        if process.is_alive():
            logger.warning("worker process %d did not stop in time, killing it", process.pid)
            process.kill()
            process.join()
    logger.info("all worker processes stopped")


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(process)d %(name)s %(levelname)s %(message)s",
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m seedcrawl.worker", description="Run crawl workers.")
    parser.add_argument("--workers", type=int, default=1, help="worker processes to run")
    parser.add_argument(
        "--concurrency", type=int, default=DEFAULT_CONCURRENCY, help="lease loops per worker process"
    )
    parser.add_argument("--chaos", action="store_true", help="SIGKILL a random worker process periodically")
    parser.add_argument(
        "--chaos-interval",
        type=float,
        default=DEFAULT_CHAOS_INTERVAL_SECONDS,
        help="seconds between chaos kills (default %(default)s)",
    )
    args = parser.parse_args(argv)
    if args.workers < 1 or args.concurrency < 1:
        parser.error("--workers and --concurrency must be at least 1")
    if Settings().anthropic_api_key is None:
        parser.error("ANTHROPIC_API_KEY is not set; workers need it to judge domains")
    configure_logging()
    supervise(args.workers, worker_process, (args.concurrency,), args.chaos_interval if args.chaos else None)


if __name__ == "__main__":
    main()
