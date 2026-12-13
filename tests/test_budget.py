from decimal import Decimal

from seedcrawl import budget, frontier

D = Decimal


def make_job(conn, job_id="j1", pages=10, usd="1", minutes=5, status="running", started=True):
    conn.execute(
        """INSERT INTO jobs (id, looking_for, seeds, mode, budget_pages, budget_usd,
                             budget_minutes, status, started_at)
           VALUES (%s, 'x', '[]', 'priority', %s, %s, %s, %s,
                   CASE WHEN %s THEN now() ELSE NULL END)""",
        (job_id, pages, usd, minutes, status, started),
    )


def fetch_pages(conn, pages, job_id="j1"):
    """Count pages as fetched, as page reservations would."""
    conn.execute("UPDATE jobs SET pages_fetched = pages_fetched + %s WHERE id = %s", (pages, job_id))


def job_row(conn, job_id="j1"):
    return conn.execute(
        "SELECT status, stop_reason, pages_fetched, usd_spent, finished_at FROM jobs WHERE id = %s",
        (job_id,),
    ).fetchone()


def today_spend(conn):
    return conn.execute(
        "SELECT usd FROM spend_daily WHERE day = (now() AT TIME ZONE 'utc')::date"
    ).fetchone()[0]


def test_check_is_none_under_all_limits(conn):
    make_job(conn)
    fetch_pages(conn, 3)
    budget.charge(conn, "j1", usd=D("0.5"))
    assert budget.check(conn, "j1", daily_cap=D("10")) is None


def test_pages_budget_reached(conn):
    make_job(conn, pages=10)
    fetch_pages(conn, 9)
    assert budget.check(conn, "j1", daily_cap=D("10")) is None
    fetch_pages(conn, 1)
    assert budget.check(conn, "j1", daily_cap=D("10")) == "budget_pages"


def test_usd_budget_reached(conn):
    make_job(conn, usd="0.5")
    budget.charge(conn, "j1", usd=D("0.5"))
    assert budget.check(conn, "j1", daily_cap=D("10")) == "budget_usd"


def test_minutes_budget_measured_from_started_at(conn):
    make_job(conn, minutes=5)
    assert budget.check(conn, "j1", daily_cap=D("10")) is None
    conn.execute("UPDATE jobs SET started_at = now() - interval '5 minutes' WHERE id = 'j1'")
    assert budget.check(conn, "j1", daily_cap=D("10")) == "budget_minutes"


def test_minutes_budget_ignored_before_start(conn):
    make_job(conn, minutes=5, started=False)
    assert budget.check(conn, "j1", daily_cap=D("10")) is None


def test_daily_cap_applies_to_any_job(conn):
    make_job(conn, "a")
    make_job(conn, "b")
    budget.charge(conn, "a", usd=D("0.02"))
    assert budget.check(conn, "b", daily_cap=D("0.01")) == "daily_cap"
    assert budget.check(conn, "a", daily_cap=D("0.01")) == "daily_cap"


def test_daily_cap_defaults_to_settings(conn, monkeypatch):
    monkeypatch.setenv("DAILY_USD_CAP", "0.01")
    make_job(conn)
    budget.charge(conn, "j1", usd=D("0.01"))
    assert budget.check(conn, "j1") == "daily_cap"


def test_daily_cap_wins_over_job_budgets(conn):
    make_job(conn, pages=1, usd="0.01")
    fetch_pages(conn, 1)
    budget.charge(conn, "j1", usd=D("0.02"))
    assert budget.check(conn, "j1", daily_cap=D("0.01")) == "daily_cap"
    assert budget.check(conn, "j1", daily_cap=D("10")) == "budget_usd"


def test_charge_accumulates_exactly(conn):
    make_job(conn)
    for _ in range(3):
        budget.charge(conn, "j1", usd=D("0.000123"))
    _, _, pages, usd, _ = job_row(conn)
    assert (pages, usd) == (0, D("0.000369"))
    assert today_spend(conn) == D("0.000369")


def test_stop_job_stops_leasing_and_cancels_queued(conn):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0)
    assert budget.stop_job(conn, "j1", "stopped", "budget_pages") is True
    assert frontier.lease(conn, "w") is None
    assert conn.execute("SELECT state FROM frontier").fetchone()[0] == "cancelled"


def test_stop_job_leaves_leased_rows_and_other_jobs(conn):
    make_job(conn, "a")
    make_job(conn, "b")
    frontier.enqueue(conn, "a", "https://a.com/", "a.com", "seed", 1.0)
    frontier.enqueue(conn, "a", "https://a.com/2", "a.com", "seed", 0.5)
    frontier.enqueue(conn, "b", "https://b.com/", "b.com", "seed", 0.1)
    held = frontier.lease(conn, "w")
    budget.stop_job(conn, "a", "stopped", "budget_usd")
    assert frontier.commit(conn, held) is True
    states = dict(conn.execute("SELECT url, state FROM frontier").fetchall())
    assert states == {
        "https://a.com/": "done",
        "https://a.com/2": "cancelled",
        "https://b.com/": "queued",
    }


def test_stop_job_records_status_and_one_event(conn):
    make_job(conn)
    fetch_pages(conn, 4)
    budget.charge(conn, "j1", usd=D("0.25"))
    assert budget.stop_job(conn, "j1", "stopped", "budget_usd") is True
    status, reason, _, _, finished_at = job_row(conn)
    assert (status, reason) == ("stopped", "budget_usd")
    assert finished_at is not None
    events = conn.execute("SELECT type, payload FROM events").fetchall()
    assert events == [
        (
            "job_finished",
            {"status": "stopped", "stop_reason": "budget_usd", "pages_fetched": 4, "usd_spent": "0.250000"},
        )
    ]


def test_stop_job_on_finished_job_is_a_noop(conn):
    make_job(conn)
    assert budget.stop_job(conn, "j1", "done", None) is True
    assert budget.stop_job(conn, "j1", "stopped", "budget_pages") is False
    assert job_row(conn)[:2] == ("done", None)
    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 1


def test_stop_job_unknown_job(conn):
    assert budget.stop_job(conn, "missing", "stopped", "x") is False


def test_budget_hit_with_leases_in_flight(conn):
    make_job(conn, usd="0.30")
    for host in "abcd":
        frontier.enqueue(conn, "j1", f"https://{host}.com/", f"{host}.com", "seed", 1.0)
    held = [frontier.lease(conn, f"w{i}") for i in range(3)]
    assert all(held)

    charges = [D("0.11"), D("0.12"), D("0.13")]
    fetch_pages(conn, 1)
    budget.charge(conn, "j1", usd=charges[0])
    fetch_pages(conn, 1)
    budget.charge(conn, "j1", usd=charges[1])
    assert budget.check(conn, "j1", daily_cap=D("10")) is None
    fetch_pages(conn, 1)
    budget.charge(conn, "j1", usd=charges[2])
    reason = budget.check(conn, "j1", daily_cap=D("10"))
    assert reason == "budget_usd"
    budget.stop_job(conn, "j1", "stopped", reason)

    assert [frontier.commit(conn, lease) for lease in held] == [True, True, True]
    assert frontier.lease(conn, "w4") is None
    status, _, pages, usd, _ = job_row(conn)
    assert (status, pages) == ("stopped", 3)
    assert usd == sum(charges, D("0")) == D("0.36")
