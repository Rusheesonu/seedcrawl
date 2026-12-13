"""Crawl workers: the lease loop, the worker process and the command line.

    python -m seedcrawl.worker --workers N [--concurrency C] [--chaos] [--chaos-interval S]

The parent process supervises N worker processes and restarts any that die.
Each worker process runs C lease loops and one janitor task
(seedcrawl/janitor.py). Workers keep no state of their own: everything lives
in Postgres, so any process can be killed at any moment. With --chaos the supervisor SIGKILLs a random worker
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

from psycopg_pool import ConnectionPool

from seedcrawl import db
from seedcrawl.config import Settings
from seedcrawl.crawl import Crawler, CrawlSettings
from seedcrawl.fetch import Fetcher
from seedcrawl.janitor import janitor, pause
from seedcrawl.llm import Client, ToolCaller

logger = logging.getLogger(__name__)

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
            await pause(stop_event, random.uniform(*settings.idle_sleep))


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


def io_slots(concurrency: int) -> int:
    """Threads, and database connections, one worker process needs at most.

    Each lease loop can have a work call and a lease renewal in flight at
    once; the spare covers the janitor's sweep and the job starter, which
    holds a connection across its model call.
    """
    return 2 * concurrency + IO_THREADS_SPARE


def use_io_threads(concurrency: int) -> None:
    """Give this process's database calls their own thread pool, sized so a
    lease renewal never queues behind other work until its lease expires. DNS
    lookups run on separate threads (seedcrawl/netguard.py).
    """
    executor = ThreadPoolExecutor(max_workers=io_slots(concurrency), thread_name_prefix="seedcrawl-io")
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
        with db.pool(settings.database_url, size=io_slots(concurrency)) as pool:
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
