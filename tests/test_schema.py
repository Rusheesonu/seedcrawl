import psycopg
import pytest

from seedcrawl.db import apply_schema

EXPECTED_TABLES = {
    "api_keys",
    "jobs",
    "domains",
    "frontier",
    "host_clock",
    "fetch_log",
    "events",
    "spend_daily",
    "links",
}


def test_schema_applies_twice(conn):
    apply_schema(conn)
    apply_schema(conn)
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
    ).fetchall()
    assert EXPECTED_TABLES <= {name for (name,) in rows}


def test_check_constraint_rejects_bad_mode(conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO jobs (id, looking_for, seeds, mode, budget_pages, budget_usd,"
            " budget_minutes, status) VALUES ('j1', 'x', '[]', 'bogus', 1, 1, 1, 'queued')"
        )
