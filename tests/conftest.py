import psycopg
import pytest

from seedcrawl.config import Settings
from seedcrawl.db import apply_schema, connect

TABLES = "api_keys, jobs, domains, frontier, host_clock, fetch_log, events, spend_daily, links"


@pytest.fixture(scope="session")
def _schema_ready():
    # _env_file=None: tests never read the developer's .env.
    url = Settings(_env_file=None).test_database_url
    try:
        with connect(url) as setup_conn:
            setup_conn.execute("DROP SCHEMA public CASCADE")
            setup_conn.execute("CREATE SCHEMA public")
            apply_schema(setup_conn)
    except psycopg.OperationalError as exc:
        pytest.skip(f"TEST_DATABASE_URL is unreachable ({url}): {exc}")
    return url


@pytest.fixture
def conn(_schema_ready):
    with connect(_schema_ready) as connection:
        connection.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
        yield connection
