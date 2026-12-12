"""Postgres-backed URL frontier.

Workers are stateless and may die at any moment, so every claim on a URL is a
lease with an expiry and a fencing token. A result is only accepted if the
token that produced it is still the current one (see `commit`).

All functions take a psycopg connection and are synchronous. Functions that
read then write open their own transaction block (a savepoint if the caller
already has one), except `commit` and `fail`, which join the caller's.
"""

from dataclasses import dataclass
from uuid import UUID

import psycopg

from seedcrawl.config import HOST_DELAY_SECONDS

MAX_ATTEMPTS = 3
LEASE_CANDIDATES = 8


@dataclass
class Lease:
    id: int
    job_id: str
    url: str
    domain: str
    kind: str
    token: UUID


def enqueue(
    conn: psycopg.Connection,
    job_id: str,
    url: str,
    domain: str,
    kind: str,
    priority: float,
) -> bool:
    """Add a URL to a job's frontier. Returns True if it was not already there.

    FIFO jobs ignore the given priority and store 0, so ordering falls to `seq`.
    """
    cur = conn.execute(
        """
        INSERT INTO frontier (job_id, url, domain, kind, priority, state)
        SELECT j.id, %(url)s, %(domain)s, %(kind)s,
               CASE WHEN j.mode = 'fifo' THEN 0 ELSE %(priority)s END, 'queued'
        FROM jobs j WHERE j.id = %(job_id)s
        ON CONFLICT (job_id, url) DO NOTHING
        """,
        {"job_id": job_id, "url": url, "domain": domain, "kind": kind, "priority": priority},
    )
    return cur.rowcount == 1


# Candidates are the best queued rows of running jobs whose host is free.
# SKIP LOCKED lets concurrent workers pass over rows another worker is
# already looking at instead of queueing behind them.
_CANDIDATES = """
    SELECT f.id, f.job_id, f.url, f.domain, f.kind
    FROM frontier f
    JOIN jobs j ON j.id = f.job_id AND j.status = 'running'
    LEFT JOIN host_clock h ON h.host = f.domain
    WHERE f.state = 'queued'
      AND (h.next_allowed_at IS NULL OR h.next_allowed_at <= now())
    ORDER BY f.priority DESC, f.seq ASC
    FOR UPDATE OF f SKIP LOCKED
    LIMIT %s
"""

# Claims the host for the duration of the lease. The WHERE makes the claim
# atomic: it only succeeds if nobody else holds the host right now.
_CLAIM_HOST = """
    INSERT INTO host_clock (host, next_allowed_at)
    VALUES (%(host)s, now() + make_interval(secs => %(secs)s))
    ON CONFLICT (host) DO UPDATE
        SET next_allowed_at = now() + make_interval(secs => %(secs)s)
        WHERE host_clock.next_allowed_at <= now()
    RETURNING host
"""

_MARK_LEASED = """
    UPDATE frontier
    SET state = 'leased', attempts = attempts + 1, worker_id = %s,
        lease_token = gen_random_uuid(),
        lease_expires_at = now() + make_interval(secs => %s)
    WHERE id = %s
    RETURNING lease_token
"""


def lease(conn: psycopg.Connection, worker_id: str, lease_seconds: int = 60) -> Lease | None:
    """Lease the best URL whose host is free, or return None.

    The host is held for `lease_seconds` (until `commit` or `fail` shortens it
    to the politeness delay), so one request per host holds across all workers
    even when a fetch outlasts the delay. A lease that expires frees its host.

    None does not prove the frontier is empty: rows that other workers are
    leasing at this instant are skipped, not waited for.

    Locking: rows are taken with FOR UPDATE SKIP LOCKED. For the host we take
    pg_try_advisory_xact_lock on the host name before touching host_clock. A
    plain upsert would block on another transaction's uncommitted host_clock
    row (or unique index entry for a new host) and serialise workers; the
    try-lock instead makes us skip that candidate at once. Only the lock
    holder can reach the upsert for a given host, so two workers can never
    both claim it, and no worker ever waits on another, so there are no
    deadlocks. A hash collision between two hosts only costs a skipped
    candidate for the length of one short transaction.
    """
    with conn.transaction():
        for cand in conn.execute(_CANDIDATES, (LEASE_CANDIDATES,)).fetchall():
            frontier_id, job_id, url, domain, kind = cand
            locked = conn.execute(
                "SELECT pg_try_advisory_xact_lock(hashtext(%s))", (domain,)
            ).fetchone()[0]
            if not locked:
                continue
            claimed = conn.execute(
                _CLAIM_HOST, {"host": domain, "secs": lease_seconds}
            ).fetchone()
            if claimed is None:
                continue
            (token,) = conn.execute(
                _MARK_LEASED, (worker_id, lease_seconds, frontier_id)
            ).fetchone()
            return Lease(frontier_id, job_id, url, domain, kind, token)
    return None


def _release_host(conn: psycopg.Connection, domain: str, host_delay: float) -> None:
    conn.execute(
        "UPDATE host_clock SET next_allowed_at = now() + make_interval(secs => %s) WHERE host = %s",
        (host_delay, domain),
    )


def commit(
    conn: psycopg.Connection, lease: Lease, host_delay: float = HOST_DELAY_SECONDS
) -> bool:
    """Mark the leased URL done, if this lease is still the current one.

    Returns False when fenced out (the lease expired and was reaped, or
    re-leased to another worker). The caller must then discard its result
    writes. This function does not commit the transaction: the caller runs it
    in the same transaction as the writes that record the result, so the
    result and the state change land together or not at all.
    """
    cur = conn.execute(
        """
        UPDATE frontier SET state = 'done'
        WHERE id = %s AND lease_token = %s AND state = 'leased'
        """,
        (lease.id, lease.token),
    )
    if cur.rowcount != 1:
        return False
    _release_host(conn, lease.domain, host_delay)
    return True


def fail(
    conn: psycopg.Connection,
    lease: Lease,
    error: str,
    host_delay: float = HOST_DELAY_SECONDS,
) -> None:
    """Give a leased URL back after a failed fetch, if this lease is current.

    The URL is requeued, or marked failed once it has used all its attempts.
    A stale token changes nothing. `error` is not stored: the schema has no
    column for it; callers log it or write an event.
    """
    cur = conn.execute(
        """
        UPDATE frontier
        SET state = CASE WHEN attempts >= %s THEN 'failed' ELSE 'queued' END,
            lease_token = NULL, lease_expires_at = NULL, worker_id = NULL
        WHERE id = %s AND lease_token = %s AND state = 'leased'
        """,
        (MAX_ATTEMPTS, lease.id, lease.token),
    )
    if cur.rowcount == 1:
        _release_host(conn, lease.domain, host_delay)


def reap(conn: psycopg.Connection) -> int:
    """Return expired leases to the queue; return how many rows changed.

    Rows that have used all their attempts become failed instead. Clearing the
    token is what fences out the worker that held the lease.
    """
    cur = conn.execute(
        """
        UPDATE frontier
        SET state = CASE WHEN attempts >= %s THEN 'failed' ELSE 'queued' END,
            lease_token = NULL, lease_expires_at = NULL, worker_id = NULL
        WHERE state = 'leased' AND lease_expires_at < now()
        """,
        (MAX_ATTEMPTS,),
    )
    return cur.rowcount


def claim_domain(
    conn: psycopg.Connection,
    job_id: str,
    domain: str,
    hops: int,
    found_from: str | None,
    evidence: str | None,
    priority: float,
) -> bool:
    """Record a newly discovered domain as a candidate. True only for the first caller."""
    cur = conn.execute(
        """
        INSERT INTO domains (job_id, domain, status, priority, hops, found_from, evidence)
        VALUES (%s, %s, 'candidate', %s, %s, %s, %s)
        ON CONFLICT (job_id, domain) DO NOTHING
        """,
        (job_id, domain, priority, hops, found_from, evidence),
    )
    return cur.rowcount == 1


def add_relevant_inlink(conn: psycopg.Connection, job_id: str, domain: str) -> None:
    """Count one more relevant domain linking to `domain`."""
    conn.execute(
        "UPDATE domains SET inlinks_relevant = inlinks_relevant + 1 WHERE job_id = %s AND domain = %s",
        (job_id, domain),
    )
