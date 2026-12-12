"""Per-job budgets and the global daily spend cap.

Spend is recorded with atomic increments, so concurrent workers never lose an
update. Money is Decimal throughout. The spend day is the UTC date, computed
in SQL so every worker agrees on it whatever its local clock says.

Stopping is cooperative. `stop_job` takes a job out of `running`, so
`frontier.lease` hands out nothing more for it. Leases already in flight can
still finish and be charged for spend, so a job can overshoot its usd budget
by at most the calls in flight (workers x one judge call), and `usd_spent` is
the actual spend.

The page budget is an exact cap: every page is reserved with `reserve_page`
before its request goes out, and a reservation is refused once the job has
stopped or reached its page budget, so `pages_fetched <= budget_pages` always.
"""

from decimal import Decimal
from uuid import UUID

import psycopg

from seedcrawl.config import Settings
from seedcrawl.db import emit_event

_TODAY = "(now() AT TIME ZONE 'utc')::date"


def charge(
    conn: psycopg.Connection, job_id: str, pages: int = 0, usd: Decimal = Decimal("0")
) -> None:
    """Add spend (and pages) to the job, and spend to today's global spend.

    Workers never charge pages here; they reserve each page with
    `reserve_page`, which respects the page budget.

    Both increments are atomic in SQL. Like `frontier.commit`, this does not
    commit: the caller runs it in its own transaction, so the job total and
    the daily total land together. Under autocommit each statement commits on
    its own.
    """
    conn.execute(
        """
        UPDATE jobs
        SET pages_fetched = COALESCE(pages_fetched, 0) + %s,
            usd_spent = COALESCE(usd_spent, 0) + %s
        WHERE id = %s
        """,
        (pages, usd, job_id),
    )
    conn.execute(
        f"""
        INSERT INTO spend_daily (day, usd) VALUES ({_TODAY}, %s)
        ON CONFLICT (day) DO UPDATE SET usd = COALESCE(spend_daily.usd, 0) + EXCLUDED.usd
        """,
        (usd,),
    )


def reserve_page(
    conn: psycopg.Connection, job_id: str, frontier_id: int, lease_token: UUID
) -> tuple[int, int] | None:
    """Count one page against a running job's page budget, if it has one left.

    Returns (pages_fetched, budget_pages) after the reservation, or None when
    the job is not running, has no page left, or the lease (frontier_id,
    lease_token) is no longer current; then no request may be sent.
    The test and the increment are one statement, so concurrent workers can
    never take the job past its budget. Like `charge`, this does not commit.
    """
    return conn.execute(
        """
        UPDATE jobs SET pages_fetched = COALESCE(pages_fetched, 0) + 1
        WHERE id = %s AND status = 'running' AND COALESCE(pages_fetched, 0) < budget_pages
          AND EXISTS (
              SELECT 1 FROM frontier
              WHERE id = %s AND lease_token = %s AND state = 'leased'
          )
        RETURNING pages_fetched, budget_pages
        """,
        (job_id, frontier_id, lease_token),
    ).fetchone()


def check(
    conn: psycopg.Connection, job_id: str, daily_cap: Decimal | None = None
) -> str | None:
    """Return why the job must stop, or None to carry on.

    Reasons are checked in this order: daily_cap, budget_usd, budget_pages,
    budget_minutes. Reaching a limit counts as hitting it. Minutes run from
    `started_at`, so a job that has not started never times out.
    """
    if daily_cap is None:
        daily_cap = Settings().daily_usd_cap
    row = conn.execute(
        f"""
        SELECT COALESCE((SELECT usd FROM spend_daily WHERE day = {_TODAY}), 0) >= %s,
               COALESCE(usd_spent, 0) >= budget_usd,
               COALESCE(pages_fetched, 0) >= budget_pages,
               started_at IS NOT NULL
                   AND now() >= started_at + make_interval(mins => budget_minutes)
        FROM jobs WHERE id = %s
        """,
        (daily_cap, job_id),
    ).fetchone()
    if row is None:
        return None
    reasons = ("daily_cap", "budget_usd", "budget_pages", "budget_minutes")
    return next((reason for reason, hit in zip(reasons, row) if hit), None)


def stop_job(
    conn: psycopg.Connection, job_id: str, status: str, reason: str | None
) -> bool:
    """Finish a queued or running job. Returns True if this call changed it.

    A job that already finished is left alone and False is returned, so a
    second stop cannot overwrite the first reason or write a second event.
    The job's queued frontier rows are cancelled so the lease query stops
    scanning them. Leased rows are untouched: those workers can still commit.
    """
    with conn.transaction():
        row = conn.execute(
            """
            UPDATE jobs
            SET status = %s, stop_reason = %s, finished_at = now(), client_ip = NULL
            WHERE id = %s AND status IN ('queued', 'running')
            RETURNING pages_fetched, usd_spent
            """,
            (status, reason, job_id),
        ).fetchone()
        if row is None:
            return False
        pages_fetched, usd_spent = row
        conn.execute(
            "UPDATE frontier SET state = 'cancelled' WHERE job_id = %s AND state = 'queued'",
            (job_id,),
        )
        payload = {
            "status": status,
            "stop_reason": reason,
            "pages_fetched": pages_fetched,
            "usd_spent": str(usd_spent),
        }
        emit_event(conn, job_id, "job_finished", payload)
    return True
