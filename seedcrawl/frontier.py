"""Postgres-backed URL frontier.

Workers are stateless and may die at any moment, so every claim on a URL is a
lease with an expiry and a fencing token. A result is only accepted if the
token that produced it is still the current one (see `commit`).

All functions take a psycopg connection and are synchronous. Functions that
read then write open their own transaction block (a savepoint if the caller
already has one), except `commit` and `fail`, which join the caller's.
"""

import logging
from dataclasses import dataclass
from uuid import UUID, uuid4

import psycopg

from seedcrawl.config import HOST_DELAY_SECONDS, W_INLINK
from seedcrawl.priority import inlink_score

logger = logging.getLogger(__name__)

# fail() is called when processing a URL went wrong, so it gives up quickly.
MAX_ATTEMPTS = 3
# reap() is called when a worker died or stalled, which is rarely the URL's
# fault; it only gives up on a URL that keeps killing workers.
MAX_REAP_ATTEMPTS = 10
LEASE_CANDIDATES = 8
# First key of the two-key advisory lock taken per host, so it cannot collide
# with advisory locks used elsewhere (for example the reaper's).
HOST_LOCK_NAMESPACE = 0x5EEDC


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


# Candidates are the best queued row of each free host, across running jobs,
# then the best 8 of those. One row per host keeps a hot domain with many
# queued pages from filling every candidate slot with rows we cannot lease.
# FOR UPDATE cannot be combined with DISTINCT, so the rows are picked in the
# subquery and then locked by id in the outer query; SKIP LOCKED there passes
# over any row a peer is leasing right now. The state check is repeated on the
# outer row because FOR UPDATE re-evaluates only that relation's own quals
# after waiting for a lock; the subquery conditions are not re-checked.
_CANDIDATES = """
    SELECT f.id, f.job_id, f.url, f.domain, f.kind
    FROM frontier f
    WHERE f.state = 'queued' AND f.id IN (
        SELECT DISTINCT ON (f2.domain) f2.id
        FROM frontier f2
        JOIN jobs j ON j.id = f2.job_id AND j.status = 'running'
        LEFT JOIN host_clock h ON h.host = f2.domain
        WHERE f2.state = 'queued'
          AND (h.next_allowed_at IS NULL OR h.next_allowed_at <= now())
        ORDER BY f2.domain, f2.priority DESC, f2.seq ASC
    )
    ORDER BY f.priority DESC, f.seq ASC
    FOR UPDATE OF f SKIP LOCKED
    LIMIT %s
"""

# Claims the host for the duration of the lease. The WHERE makes the claim
# atomic: it only succeeds if nobody else holds the host right now.
_CLAIM_HOST = """
    INSERT INTO host_clock (host, next_allowed_at, holder)
    VALUES (%(host)s, now() + make_interval(secs => %(secs)s), %(token)s)
    ON CONFLICT (host) DO UPDATE
        SET next_allowed_at = now() + make_interval(secs => %(secs)s),
            holder = %(token)s
        WHERE host_clock.next_allowed_at <= now()
    RETURNING host
"""

_MARK_LEASED = """
    UPDATE frontier
    SET state = 'leased', attempts = attempts + 1, worker_id = %s,
        lease_token = %s,
        lease_expires_at = now() + make_interval(secs => %s)
    WHERE id = %s AND state = 'queued'
    RETURNING id
"""


def lease(conn: psycopg.Connection, worker_id: str, lease_seconds: int = 60) -> Lease | None:
    """Lease the best URL whose host is free, or return None.

    The host is held for `lease_seconds` (until `commit` or `fail` shortens it
    to the politeness delay), so one request per host holds across all workers
    even when a fetch outlasts the delay. A lease that expires frees its host.

    None does not prove the frontier is empty: rows that other workers are
    leasing at this instant are skipped, not waited for.

    Locking: rows are taken with FOR UPDATE SKIP LOCKED. For the host we take
    a try-lock, pg_try_advisory_xact_lock(HOST_LOCK_NAMESPACE, hashtext(host)),
    before the host_clock upsert. Only the lock holder can claim a given host
    (including a host with no host_clock row yet, which row locks cannot
    cover), and a worker that fails the try-lock skips that candidate instead
    of waiting. The one place a lease can wait is on a host_clock row that a
    committing worker has just released, until that worker's short
    transaction ends; that wait cannot deadlock because the committer takes no
    further locks. A hash collision between two hosts only costs a skipped
    candidate.

    Called inside an outer transaction, the advisory lock and host_clock row
    stay held until the outer commit. A job stopped concurrently can still
    receive one more lease; that is tolerated by design.
    """
    token = uuid4()
    with conn.transaction():
        for cand in conn.execute(_CANDIDATES, (LEASE_CANDIDATES,)).fetchall():
            frontier_id, job_id, url, domain, kind = cand
            locked = conn.execute(
                "SELECT pg_try_advisory_xact_lock(%s, hashtext(%s))",
                (HOST_LOCK_NAMESPACE, domain),
            ).fetchone()[0]
            if not locked:
                continue
            claimed = conn.execute(
                _CLAIM_HOST, {"host": domain, "secs": lease_seconds, "token": token}
            ).fetchone()
            if claimed is None:
                continue
            marked = conn.execute(
                _MARK_LEASED, (worker_id, token, lease_seconds, frontier_id)
            ).fetchone()
            if marked is None:
                # A peer took this row after our snapshot. Give the host back
                # so it is never held without a lease, and try the next one.
                _free_host(conn, domain, token)
                continue
            return Lease(frontier_id, job_id, url, domain, kind, token)
    return None


def _free_host(conn: psycopg.Connection, domain: str, token: UUID) -> None:
    conn.execute(
        "UPDATE host_clock SET next_allowed_at = now(), holder = NULL WHERE host = %s AND holder = %s",
        (domain, token),
    )


def _release_host(conn: psycopg.Connection, lease: Lease, host_delay: float) -> None:
    """Start the politeness delay, but only if this lease still holds the host.

    A lease that expired and lost the host to another worker must not shorten
    that worker's hold.
    """
    conn.execute(
        """
        UPDATE host_clock
        SET next_allowed_at = now() + make_interval(secs => %s), holder = NULL
        WHERE host = %s AND holder = %s
        """,
        (host_delay, lease.domain, lease.token),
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
    _release_host(conn, lease, host_delay)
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
    column for it; it is logged at info level.
    """
    logger.info("fetch failed for %s (job %s): %s", lease.url, lease.job_id, error)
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
        _release_host(conn, lease, host_delay)


def cancel_unfetched(
    conn: psycopg.Connection, lease: Lease, host_delay: float = HOST_DELAY_SECONDS
) -> None:
    """Give back a leased URL that was never fetched because its job ran out of pages.

    The row is cancelled like the job's queued rows once the job has stopped
    (or requeued if the job still runs). It is neither done nor failed. A
    stale token changes nothing.
    """
    cur = conn.execute(
        """
        UPDATE frontier f
        SET state = CASE WHEN j.status <> 'running' THEN 'cancelled' ELSE 'queued' END,
            lease_token = NULL, lease_expires_at = NULL, worker_id = NULL
        FROM jobs j
        WHERE j.id = f.job_id AND f.id = %s AND f.lease_token = %s AND f.state = 'leased'
        """,
        (lease.id, lease.token),
    )
    if cur.rowcount == 1:
        _release_host(conn, lease, host_delay)


def renew(conn: psycopg.Connection, lease: Lease, lease_seconds: float) -> bool:
    """Push the lease's expiry, and its hold on the host, lease_seconds from now.

    Returns False if the lease is no longer current (reaped, re-leased or
    already committed); the caller has been fenced out and must stop.
    """
    with conn.transaction():
        cur = conn.execute(
            """
            UPDATE frontier SET lease_expires_at = now() + make_interval(secs => %s)
            WHERE id = %s AND lease_token = %s AND state = 'leased'
            """,
            (lease_seconds, lease.id, lease.token),
        )
        if cur.rowcount != 1:
            return False
        conn.execute(
            """
            UPDATE host_clock SET next_allowed_at = now() + make_interval(secs => %s)
            WHERE host = %s AND holder = %s
            """,
            (lease_seconds, lease.domain, lease.token),
        )
    return True


def reap(conn: psycopg.Connection) -> int:
    """Return expired leases to the queue; return how many rows changed.

    Rows leased MAX_REAP_ATTEMPTS times become failed instead, and rows of a
    job that is no longer running become cancelled, since that job never
    leases again. Clearing the token is what fences out the worker that held
    the lease.
    """
    cur = conn.execute(
        """
        UPDATE frontier f
        SET state = CASE
                WHEN j.status <> 'running' THEN 'cancelled'
                WHEN f.attempts >= %s THEN 'failed'
                ELSE 'queued'
            END,
            lease_token = NULL, lease_expires_at = NULL, worker_id = NULL
        FROM jobs j
        WHERE j.id = f.job_id AND f.state = 'leased' AND f.lease_expires_at < now()
        """,
        (MAX_REAP_ATTEMPTS,),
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
    """Count one more relevant domain linking to `domain`.

    In a priority job the extra inlink also raises the domain's priority and
    that of its queued home row by the exact change in the inlink term, so the
    stored priority stays equal to what `priority()` would now compute. Rows
    already leased or done are left alone. FIFO jobs only count the inlink.
    """
    with conn.transaction():
        row = conn.execute(
            """
            UPDATE domains d SET inlinks_relevant = d.inlinks_relevant + 1
            FROM jobs j
            WHERE d.job_id = %s AND d.domain = %s AND j.id = d.job_id
            RETURNING d.inlinks_relevant, j.mode
            """,
            (job_id, domain),
        ).fetchone()
        if row is None or row[1] != "priority":
            return
        count = row[0]
        delta = W_INLINK * (inlink_score(count) - inlink_score(count - 1))
        conn.execute(
            "UPDATE domains SET priority = COALESCE(priority, 0) + %s WHERE job_id = %s AND domain = %s",
            (delta, job_id, domain),
        )
        conn.execute(
            """
            UPDATE frontier SET priority = priority + %s
            WHERE job_id = %s AND domain = %s AND kind = 'home' AND state = 'queued'
            """,
            (delta, job_id, domain),
        )
