from importlib import resources

import psycopg
from psycopg_pool import ConnectionPool


def connect(url: str) -> psycopg.Connection:
    return psycopg.connect(url, autocommit=True)


def pool(url: str) -> ConnectionPool:
    return ConnectionPool(url, kwargs={"autocommit": True}, open=True)


def apply_schema(conn: psycopg.Connection) -> None:
    conn.execute(resources.files("seedcrawl").joinpath("schema.sql").read_text())
