from importlib import resources

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool


def connect(url: str) -> psycopg.Connection:
    return psycopg.connect(url, autocommit=True)


def pool(url: str, size: int = 4) -> ConnectionPool:
    return ConnectionPool(url, min_size=size, kwargs={"autocommit": True}, open=True)


def apply_schema(conn: psycopg.Connection) -> None:
    conn.execute(resources.files("seedcrawl").joinpath("schema.sql").read_text())


def emit_event(conn: psycopg.Connection, job_id: str, event_type: str, payload: dict) -> None:
    conn.execute(
        "INSERT INTO events (job_id, type, payload) VALUES (%s, %s, %s)",
        (job_id, event_type, Jsonb(payload)),
    )
