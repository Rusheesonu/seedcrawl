"""Read queries behind the API's job, domain and event endpoints."""

import psycopg

DOMAIN_STATUSES = (
    "candidate", "judging", "relevant", "irrelevant", "blocked", "unreadable", "error",
)
FINISHED = ("done", "stopped", "failed")
MAX_EVENTS_PER_POLL = 200


def job_row(conn: psycopg.Connection, job_id: str) -> dict | None:
    row = conn.execute(
        """
        SELECT status, stop_reason, looking_for, seeds, budget_pages, budget_usd, budget_minutes,
               COALESCE(pages_fetched, 0), COALESCE(usd_spent, 0), started_at, finished_at,
               settled_at IS NOT NULL, api_key_id
        FROM jobs WHERE id = %s
        """,
        (job_id,),
    ).fetchone()
    if row is None:
        return None
    keys = ("status", "stop_reason", "looking_for", "seeds", "pages", "usd", "minutes",
            "pages_fetched", "usd_spent", "started_at", "finished_at", "settled", "api_key_id")
    return dict(zip(keys, row))


def domain_counts(conn: psycopg.Connection, job_id: str) -> dict[str, int]:
    """Domains the crawl discovered, by status. Seeds (hops 0) are not discoveries."""
    rows = conn.execute(
        "SELECT status, count(*) FROM domains WHERE job_id = %s AND hops >= 1 GROUP BY status",
        (job_id,),
    ).fetchall()
    return dict(rows)


def curve_points(conn: psycopg.Connection, job_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT payload FROM events WHERE job_id = %s AND type = 'curve' ORDER BY id", (job_id,)
    ).fetchall()
    return [{"pages": payload["pages"], "relevant": payload["relevant"]} for (payload,) in rows]


def list_domains(
    conn: psycopg.Connection, job_id: str, status: str, limit: int, offset: int
) -> tuple[list[dict], int]:
    rows = conn.execute(
        """
        SELECT domain, confidence, reason, found_from, hops, first_seen, COALESCE(is_list, false),
               COALESCE(inlinks_relevant, 0), count(*) OVER ()
        FROM domains
        WHERE job_id = %s AND hops >= 1 AND status = %s
        ORDER BY first_seen, domain
        LIMIT %s OFFSET %s
        """,
        (job_id, status, limit, offset),
    ).fetchall()
    items = [
        {"domain": domain, "score": score, "reason": reason, "found_from": found_from,
         "hops": hops, "first_seen": first_seen, "is_list": is_list, "inlinks": inlinks}
        for domain, score, reason, found_from, hops, first_seen, is_list, inlinks, _ in rows
    ]
    if rows:
        return items, rows[0][-1]
    # An offset past the end returns no rows to read the total from.
    total = conn.execute(
        "SELECT count(*) FROM domains WHERE job_id = %s AND hops >= 1 AND status = %s",
        (job_id, status),
    ).fetchone()[0]
    return items, total


def events_after(conn: psycopg.Connection, job_id: str, cursor: int) -> list[tuple[int, str, dict]]:
    return conn.execute(
        """
        SELECT id, type, payload FROM events
        WHERE job_id = %s AND id > %s ORDER BY id LIMIT %s
        """,
        (job_id, cursor, MAX_EVENTS_PER_POLL),
    ).fetchall()


def is_settled(conn: psycopg.Connection, job_id: str) -> bool:
    row = conn.execute("SELECT settled_at IS NOT NULL FROM jobs WHERE id = %s", (job_id,)).fetchone()
    return row is None or row[0]


def spent_today(conn: psycopg.Connection):
    return conn.execute(
        "SELECT COALESCE((SELECT usd FROM spend_daily WHERE day = (now() AT TIME ZONE 'utc')::date), 0)"
    ).fetchone()[0]
