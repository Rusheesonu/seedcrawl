"""Creating crawl jobs and starting them.

A job is created `queued` with its seeds already in the frontier. The janitor
(seedcrawl/worker.py) starts it: one model call expands the description into
search terms, then the job goes `running` and workers can lease its URLs.
"""

import asyncio
import logging
import secrets
from dataclasses import dataclass
from decimal import Decimal

import psycopg
from psycopg.types.json import Jsonb

from seedcrawl import frontier
from seedcrawl.budget import charge, check, stop_job
from seedcrawl.config import (
    MAX_MINUTES_PER_JOB,
    MAX_PAGES_PER_JOB,
    MAX_RUNNING_JOBS_PER_KEY,
    MAX_SEEDS_PER_JOB,
    MAX_USD_PER_JOB,
)
from seedcrawl.db import emit_event
from seedcrawl.llm import JudgeCallError, ToolCaller
from seedcrawl.priority import TermExpansionError, expand_terms
from seedcrawl.urls import canonical_url, registrable_domain

logger = logging.getLogger(__name__)

MODES = ("priority", "fifo")
SEED_PRIORITY = 1.0


@dataclass(frozen=True)
class Budget:
    pages: int
    usd: Decimal
    minutes: int


class JobRejected(ValueError):
    """The request breaks one of the per-job or per-key limits."""


class TooManyJobs(JobRejected):
    """The key, or the open demo, already has its maximum number of queued or running jobs."""


@dataclass(frozen=True)
class OpenLimits:
    """Limits on jobs started without a key: running jobs in all and per client
    address, each job's budget, and their spend today."""

    total: int
    pages: int
    usd: Decimal
    minutes: int
    daily_usd: Decimal
    per_client: int = 1

    def budget_text(self) -> str:
        return f"{self.pages} pages, ${self.usd:.2f} and {self.minutes} minutes"


class OpenSpendReached(JobRejected):
    """Keyless jobs have spent today's open budget."""


# First key of the transaction lock that makes open requests take turns,
# distinct from the other 0x5EEDx advisory lock namespaces.
OPEN_JOBS_LOCK_NAMESPACE = 0x5EEE0
NUMBER_WORDS = {1: "One", 2: "Two", 3: "Three", 4: "Four", 5: "Five"}


def create_job(
    conn: psycopg.Connection,
    api_key_id: int | None,
    seeds: list[str],
    looking_for: str,
    budget: Budget,
    mode: str = "priority",
    expand_search: bool = False,
    client_ip: str | None = None,
    open_limits: OpenLimits | None = None,
) -> str:
    """Validate the request, store the job as queued and enqueue its seeds.

    Each seed's domain is recorded as relevant with hops 0, so it is never
    judged and its links count as relevant inlinks. A job without a key is
    held to open_limits when given. Raises JobRejected.
    """
    seed_urls = _valid_seeds(seeds)
    _check_request(looking_for, budget, mode)
    job_id = secrets.token_urlsafe(16)
    with conn.transaction():
        if api_key_id is not None:
            _check_running_jobs(conn, api_key_id)
        elif open_limits is not None:
            _check_open_budget(budget, open_limits)
            _check_open_jobs(conn, client_ip, open_limits)
        conn.execute(
            """
            INSERT INTO jobs (id, api_key_id, looking_for, seeds, mode, expand_search,
                              budget_pages, budget_usd, budget_minutes, status, client_ip)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'queued', %s)
            """,
            (job_id, api_key_id, looking_for.strip(), Jsonb(seed_urls), mode, expand_search,
             budget.pages, budget.usd, budget.minutes, client_ip if api_key_id is None else None),
        )
        for url in seed_urls:
            _add_seed(conn, job_id, url)
    return job_id


def _valid_seeds(seeds: list[str]) -> list[str]:
    if not 1 <= len(seeds) <= MAX_SEEDS_PER_JOB:
        raise JobRejected(f"seeds must hold 1 to {MAX_SEEDS_PER_JOB} urls")
    canonical = []
    for seed in seeds:
        url = canonical_url(seed) if isinstance(seed, str) else None
        if url is None or registrable_domain(url) is None:
            raise JobRejected(f"seed is not an http(s) url on a public domain: {seed!r}")
        canonical.append(url)
    return list(dict.fromkeys(canonical))


def _check_request(looking_for: str, budget: Budget, mode: str) -> None:
    if not looking_for or not looking_for.strip():
        raise JobRejected("looking_for must not be empty")
    if mode not in MODES:
        raise JobRejected(f"mode must be one of {', '.join(MODES)}")
    if not 1 <= budget.pages <= MAX_PAGES_PER_JOB:
        raise JobRejected(f"budget pages must be 1 to {MAX_PAGES_PER_JOB}")
    if not Decimal("0") < budget.usd <= Decimal(str(MAX_USD_PER_JOB)):
        raise JobRejected(f"budget usd must be above 0 and at most {MAX_USD_PER_JOB:.2f}")
    if not 1 <= budget.minutes <= MAX_MINUTES_PER_JOB:
        raise JobRejected(f"budget minutes must be 1 to {MAX_MINUTES_PER_JOB}")


def _check_running_jobs(conn: psycopg.Connection, api_key_id: int) -> None:
    # Locking the key row makes two concurrent requests for one key take turns.
    conn.execute("SELECT 1 FROM api_keys WHERE id = %s FOR UPDATE", (api_key_id,))
    active = conn.execute(
        "SELECT count(*) FROM jobs WHERE api_key_id = %s AND status IN ('queued', 'running')",
        (api_key_id,),
    ).fetchone()[0]
    if active >= MAX_RUNNING_JOBS_PER_KEY:
        raise TooManyJobs(f"at most {MAX_RUNNING_JOBS_PER_KEY} jobs may run at once per key")


def _check_open_budget(budget: Budget, limits: OpenLimits) -> None:
    if budget.pages > limits.pages or budget.usd > limits.usd or budget.minutes > limits.minutes:
        raise JobRejected(f"Crawls without a key are limited to {limits.budget_text()}.")


def _check_open_jobs(conn: psycopg.Connection, client_ip: str | None, limits: OpenLimits) -> None:
    if client_ip is None:
        raise JobRejected("I can't tell which address this request came from, so I can't start a crawl without a key.")
    # One open request at a time, so two cannot both take the last slot.
    conn.execute("SELECT pg_advisory_xact_lock(%s, 0)", (OPEN_JOBS_LOCK_NAMESPACE,))
    spent = conn.execute(
        """
        SELECT COALESCE(sum(usd_spent), 0) FROM jobs
        WHERE api_key_id IS NULL AND created_at >= (now() AT TIME ZONE 'utc')::date AT TIME ZONE 'utc'
        """
    ).fetchone()[0]
    if spent >= limits.daily_usd:
        raise OpenSpendReached("Today's budget for crawls without a key is spent. Try again after 00:00 UTC.")
    total, from_client = conn.execute(
        """
        SELECT count(*), count(*) FILTER (WHERE client_ip = %s)
        FROM jobs WHERE api_key_id IS NULL AND status IN ('queued', 'running')
        """,
        (client_ip,),
    ).fetchone()
    if total >= limits.total:
        count = NUMBER_WORDS.get(limits.total, str(limits.total))
        noun = "crawl is" if limits.total == 1 else "crawls are"
        raise TooManyJobs(f"{count} open {noun} already running. Try again in a few minutes.")
    if from_client >= limits.per_client:
        raise TooManyJobs("You already have an open crawl running. Try again when it finishes.")


def _add_seed(conn: psycopg.Connection, job_id: str, url: str) -> None:
    domain = registrable_domain(url)
    conn.execute(
        """
        INSERT INTO domains (job_id, domain, status, confidence, reason, hops)
        VALUES (%s, %s, 'relevant', 1.0, 'seed', 0)
        ON CONFLICT (job_id, domain) DO NOTHING
        """,
        (job_id, domain),
    )
    frontier.enqueue(conn, job_id, url, domain, "seed", SEED_PRIORITY)


async def start_job(
    conn: psycopg.Connection,
    job_id: str,
    client: ToolCaller,
    daily_cap: Decimal,
) -> bool:
    """Expand a queued job's search terms and set it running. True if it started.

    Async because term expansion is a model call. The database steps are short
    and run in a thread so the caller's event loop keeps serving leases. A job
    stopped while its terms were being expanded stays stopped. A failed
    expansion is still charged for whatever the model call cost.
    """
    looking_for = await asyncio.to_thread(_queued_looking_for, conn, job_id)
    if looking_for is None:
        return False
    reason = await asyncio.to_thread(check, conn, job_id, daily_cap)
    if reason is not None:
        await asyncio.to_thread(stop_job, conn, job_id, "done", reason)
        return False
    try:
        expansion = await expand_terms(looking_for, client)
    except (TermExpansionError, JudgeCallError) as exc:
        logger.warning("term expansion failed for job %s: %s", job_id, exc)
        await asyncio.to_thread(_fail_start, conn, job_id, Decimal(str(exc.usd)))
        return False
    return await asyncio.to_thread(
        _mark_running, conn, job_id, expansion.terms, Decimal(str(expansion.usd))
    )


def _queued_looking_for(conn: psycopg.Connection, job_id: str) -> str | None:
    row = conn.execute(
        "SELECT looking_for FROM jobs WHERE id = %s AND status = 'queued'", (job_id,)
    ).fetchone()
    return row[0] if row else None


def _fail_start(conn: psycopg.Connection, job_id: str, usd: Decimal) -> None:
    with conn.transaction():
        charge(conn, job_id, usd=usd)
        stop_job(conn, job_id, "failed", "term_expansion_failed")


def _mark_running(conn: psycopg.Connection, job_id: str, terms: list[str], usd: Decimal) -> bool:
    with conn.transaction():
        charge(conn, job_id, usd=usd)
        started = conn.execute(
            """
            UPDATE jobs SET terms = %s, status = 'running', started_at = now()
            WHERE id = %s AND status = 'queued'
            RETURNING id
            """,
            (Jsonb(terms), job_id),
        ).fetchone()
        if started is not None:
            emit_event(conn, job_id, "job_started", {"terms": terms})
    return started is not None


def stop_if_over_budget(conn: psycopg.Connection, job_id: str, daily_cap: Decimal) -> bool:
    """Finish the job as done if it hit a budget or the daily cap. True if this call stopped it."""
    reason = check(conn, job_id, daily_cap)
    return reason is not None and stop_job(conn, job_id, "done", reason)
