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
from decimal import Decimal

import psycopg
from psycopg_pool import ConnectionPool

from seedcrawl import db, frontier, jobs
from seedcrawl.budget import stop_job
from seedcrawl.config import Settings
from seedcrawl.crawl import Crawler, CrawlSettings, settle_failed_homes
from seedcrawl.fetch import Fetcher
from seedcrawl.llm import Client, ToolCaller

logger = logging.getLogger(__name__)

# First key of the janitor's advisory lock; distinct from frontier.HOST_LOCK_NAMESPACE.
JANITOR_LOCK_NAMESPACE = 0x5EEDD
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
    """Start queued jobs, reap expired leases and finish jobs, every janitor_interval.

    Every worker process runs one; an advisory lock lets one pass run at a
    time across the cluster.
    """
    while not stop_event.is_set():
        try:
            await _janitor_pass(pool, client, settings.daily_cap)
        except Exception:
            logger.exception("janitor pass failed")
        await _pause(stop_event, settings.janitor_interval)


async def _janitor_pass(pool: ConnectionPool, client: ToolCaller, daily_cap: Decimal) -> None:
    # A session-level lock needs one connection from lock to unlock. If this
    # process dies, Postgres drops the connection and the lock with it.
    conn = await asyncio.to_thread(pool.getconn)
    try:
        if not await asyncio.to_thread(_try_janitor_lock, conn):
            return
        try:
            for job_id in await asyncio.to_thread(_queued_job_ids, conn):
                await jobs.start_job(conn, job_id, client, daily_cap)
            await asyncio.to_thread(_sweep, conn, daily_cap)
        finally:
            await asyncio.to_thread(_release_janitor_lock, conn)
    finally:
        await asyncio.to_thread(pool.putconn, conn)


def _try_janitor_lock(conn: psycopg.Connection) -> bool:
    return conn.execute("SELECT pg_try_advisory_lock(%s, 0)", (JANITOR_LOCK_NAMESPACE,)).fetchone()[0]


def _release_janitor_lock(conn: psycopg.Connection) -> None:
    conn.execute("SELECT pg_advisory_unlock(%s, 0)", (JANITOR_LOCK_NAMESPACE,))


def _queued_job_ids(conn: psycopg.Connection) -> list[str]:
    rows = conn.execute("SELECT id FROM jobs WHERE status = 'queued' ORDER BY created_at").fetchall()
    return [job_id for (job_id,) in rows]


def _sweep(conn: psycopg.Connection, daily_cap: Decimal) -> None:
    """Reap expired leases, settle domains whose homepage gave up, then finish
    running jobs that hit a limit or ran out of work.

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


async def serve(
    pool: ConnectionPool,
    fetcher: Fetcher,
    client: ToolCaller,
    concurrency: int,
    settings: CrawlSettings,
) -> None:
    """Run one worker process's lease loops and janitor until SIGTERM or SIGINT.

    On a signal each loop finishes its current lease. Loops still busy after
    the grace period are cancelled; their leases expire and are reaped.
    """
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    prefix = f"{socket.gethostname()}-{os.getpid()}"
    tasks = [
        asyncio.create_task(run(f"{prefix}-{i}", pool, client, stop, fetcher=fetcher, settings=settings))
        for i in range(concurrency)
    ]
    tasks.append(asyncio.create_task(janitor(pool, client, stop, settings)))
    await stop.wait()
    _, unfinished = await asyncio.wait(tasks, timeout=SHUTDOWN_GRACE_SECONDS)
    for task in unfinished:
        task.cancel()
    await asyncio.gather(*unfinished, return_exceptions=True)


def worker_process(concurrency: int) -> None:
    """Entry point of one worker process, built from Settings (.env and environment)."""
    configure_logging()
    settings = Settings()
    crawl_settings = CrawlSettings(daily_cap=settings.daily_usd_cap)
    asyncio.run(_serve_with_settings(settings, concurrency, crawl_settings))


async def _serve_with_settings(settings: Settings, concurrency: int, crawl_settings: CrawlSettings) -> None:
    fetcher = Fetcher(settings.user_agent)
    client = Client(settings.anthropic_api_key)
    try:
        with db.pool(settings.database_url, size=concurrency + 2) as pool:
            await serve(pool, fetcher, client, concurrency, crawl_settings)
    finally:
        await fetcher.aclose()


def supervise(
    workers: int,
    target: Callable[..., None],
    args: tuple = (),
    chaos_interval: float | None = None,
) -> None:
    """Keep `workers` processes running `target(*args)` until SIGTERM or SIGINT.

    A process that exits is restarted. With chaos_interval set, a random
    process is SIGKILLed that often and then restarted like any other.
    """
    context = multiprocessing.get_context("spawn")

    def start() -> multiprocessing.Process:
        process = context.Process(target=target, args=args, daemon=False)
        process.start()
        logger.info("started worker process %d", process.pid)
        return process

    stopping = False

    def request_stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    processes = [start() for _ in range(workers)]
    next_kill = time.monotonic() + chaos_interval if chaos_interval else None
    while not stopping:
        for slot, process in enumerate(processes):
            if not process.is_alive():
                logger.warning("worker process %d exited with code %s, restarting", process.pid, process.exitcode)
                processes[slot] = start()
        if next_kill is not None and time.monotonic() >= next_kill:
            victim = random.choice(processes)
            os.kill(victim.pid, signal.SIGKILL)
            logger.warning("chaos: sent SIGKILL to worker process %d", victim.pid)
            next_kill += chaos_interval
        time.sleep(SUPERVISOR_TICK_SECONDS)
    _stop_all(processes)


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
