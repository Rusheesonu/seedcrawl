from importlib import resources

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool


def connect(url: str) -> psycopg.Connection:
    return psycopg.connect(url, autocommit=True)


def pool(url: str, size: int = 4, max_size: int | None = None) -> ConnectionPool:
    return ConnectionPool(
        url, min_size=size, max_size=max_size or size, kwargs={"autocommit": True}, open=True
    )


def apply_schema(conn: psycopg.Connection) -> None:
    conn.execute(resources.files("seedcrawl").joinpath("schema.sql").read_text())


# First key of the per-job advisory lock taken around event inserts.
EVENTS_LOCK_NAMESPACE = 0x5EEDE


def emit_event(conn: psycopg.Connection, job_id: str, event_type: str, payload: dict) -> None:
    """Append an event to the job's stream.

    Readers follow a job's events by id, so ids must become visible in order.
    A sequence alone does not do that: two transactions can take ids 1 and 2
    and commit 2 first. A per-job transaction lock, held until commit, makes
    the next insert for the job wait, so a job's events commit in id order.
    Callers should insert events as late in their transaction as they can.
    """
    with conn.transaction():
        conn.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (EVENTS_LOCK_NAMESPACE, job_id)
        )
        conn.execute(
            "INSERT INTO events (job_id, type, payload) VALUES (%s, %s, %s)",
            (job_id, event_type, Jsonb(payload)),
        )
