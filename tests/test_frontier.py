import threading
import time
import uuid

from seedcrawl import frontier
from seedcrawl.db import connect


def make_job(conn, job_id="j1", mode="priority", status="running"):
    conn.execute(
        """INSERT INTO jobs (id, looking_for, seeds, mode, budget_pages, budget_usd,
                             budget_minutes, status)
           VALUES (%s, 'x', '[]', %s, 10, 1, 1, %s)""",
        (job_id, mode, status),
    )


def expire(conn, lease):
    conn.execute(
        "UPDATE frontier SET lease_expires_at = now() - interval '1s' WHERE id = %s",
        (lease.id,),
    )


def row(conn, frontier_id):
    return conn.execute(
        "SELECT state, attempts, lease_token, worker_id, priority FROM frontier WHERE id = %s",
        (frontier_id,),
    ).fetchone()


def test_enqueue_dedupes_per_job(conn):
    make_job(conn)
    assert frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0) is True
    assert frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0) is False


def test_priority_order(conn):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "home", 0.2)
    frontier.enqueue(conn, "j1", "https://b.com/", "b.com", "home", 0.9)
    frontier.enqueue(conn, "j1", "https://c.com/", "c.com", "home", 0.5)
    urls = [frontier.lease(conn, "w").url for _ in range(3)]
    assert urls == ["https://b.com/", "https://c.com/", "https://a.com/"]


def test_fifo_order(conn):
    make_job(conn, mode="fifo")
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "home", 0.2)
    frontier.enqueue(conn, "j1", "https://b.com/", "b.com", "home", 0.9)
    frontier.enqueue(conn, "j1", "https://c.com/", "c.com", "home", 0.5)
    urls = [frontier.lease(conn, "w").url for _ in range(3)]
    assert urls == ["https://a.com/", "https://b.com/", "https://c.com/"]
    assert conn.execute("SELECT DISTINCT priority FROM frontier").fetchall() == [(0.0,)]


def test_only_running_jobs_are_leased(conn):
    make_job(conn, "j1", status="queued")
    make_job(conn, "j2", status="stopped")
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0)
    frontier.enqueue(conn, "j2", "https://b.com/", "b.com", "seed", 1.0)
    assert frontier.lease(conn, "w") is None


def test_lease_sets_lease_fields(conn):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0)
    lease = frontier.lease(conn, "w1")
    state, attempts, token, worker, _ = row(conn, lease.id)
    assert (state, attempts, token, worker) == ("leased", 1, lease.token, "w1")


def test_host_politeness(conn):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/1", "a.com", "expand", 0.9)
    frontier.enqueue(conn, "j1", "https://a.com/2", "a.com", "expand", 0.8)
    frontier.enqueue(conn, "j1", "https://b.com/1", "b.com", "expand", 0.1)
    first = frontier.lease(conn, "w")
    assert first.url == "https://a.com/1"
    # a.com is held by the in-flight lease, so the lower priority other host is next
    assert frontier.lease(conn, "w").url == "https://b.com/1"
    assert frontier.lease(conn, "w") is None
    # committing releases the host only after the delay
    assert frontier.commit(conn, first, host_delay=3600) is True
    assert frontier.lease(conn, "w") is None
    conn.execute("UPDATE host_clock SET next_allowed_at = now() - interval '1s'")
    assert frontier.lease(conn, "w").url == "https://a.com/2"


def test_slow_fetch_does_not_free_host_until_lease_expires(conn):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/1", "a.com", "expand", 0.9)
    frontier.enqueue(conn, "j1", "https://a.com/2", "a.com", "expand", 0.8)
    first = frontier.lease(conn, "w", lease_seconds=60)
    assert frontier.lease(conn, "w") is None
    expire(conn, first)
    conn.execute("UPDATE host_clock SET next_allowed_at = now() - interval '1s'")
    assert frontier.lease(conn, "w").url == "https://a.com/2"


def test_expired_lease_reaped_and_old_token_fenced(conn):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0)
    old = frontier.lease(conn, "w1")
    expire(conn, old)
    conn.execute("UPDATE host_clock SET next_allowed_at = now() - interval '1s'")
    assert frontier.reap(conn) == 1
    new = frontier.lease(conn, "w2")
    assert new.id == old.id and new.token != old.token
    assert frontier.commit(conn, old) is False
    assert frontier.commit(conn, new) is True
    assert row(conn, new.id)[0] == "done"


def test_reap_leaves_live_leases_alone(conn):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0)
    lease = frontier.lease(conn, "w")
    assert frontier.reap(conn) == 0
    assert row(conn, lease.id)[0] == "leased"


def test_reap_requeues_killed_leases_until_the_poison_pill_limit(conn):
    """A worker kill is not the URL's fault, so reaping allows many more tries than fail()."""
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0)
    expected = ["queued"] * (frontier.MAX_REAP_ATTEMPTS - 1) + ["failed"]
    for state_after in expected:
        lease = frontier.lease(conn, "w")
        expire(conn, lease)
        conn.execute("UPDATE host_clock SET next_allowed_at = now() - interval '1s'")
        assert frontier.reap(conn) == 1
        state, _, token, worker, _ = row(conn, lease.id)
        assert (state, token, worker) == (state_after, None, None)
    assert frontier.lease(conn, "w") is None


def test_reap_cancels_expired_leases_of_finished_jobs(conn):
    """A finished job never leases again, so its dead leases go to cancelled, not back to the queue."""
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0)
    lease = frontier.lease(conn, "w")
    expire(conn, lease)
    conn.execute("UPDATE jobs SET status = 'stopped' WHERE id = 'j1'")
    assert frontier.reap(conn) == 1
    state, _, token, worker, _ = row(conn, lease.id)
    assert (state, token, worker) == ("cancelled", None, None)


def test_renew_extends_lease_and_host_hold(conn):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0)
    lease = frontier.lease(conn, "w", lease_seconds=5)
    assert frontier.renew(conn, lease, 600) is True
    lease_left, host_left = conn.execute(
        """SELECT extract(epoch FROM f.lease_expires_at - now()), extract(epoch FROM h.next_allowed_at - now())
           FROM frontier f JOIN host_clock h ON h.host = f.domain WHERE f.id = %s""",
        (lease.id,),
    ).fetchone()
    assert lease_left > 500 and host_left > 500


def test_renew_fails_for_a_stale_token(conn):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0)
    old = frontier.lease(conn, "w1", lease_seconds=5)
    expire(conn, old)
    conn.execute("UPDATE host_clock SET next_allowed_at = now() - interval '1s'")
    frontier.reap(conn)
    new = frontier.lease(conn, "w2", lease_seconds=5)
    assert frontier.renew(conn, old, 600) is False
    host_left = conn.execute(
        "SELECT extract(epoch FROM next_allowed_at - now()) FROM host_clock WHERE host = 'a.com'"
    ).fetchone()[0]
    assert host_left < 10
    assert frontier.renew(conn, new, 600) is True
    frontier.commit(conn, new)
    assert frontier.renew(conn, new, 600) is False


def test_commit_twice_is_fenced(conn):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0)
    lease = frontier.lease(conn, "w")
    assert frontier.commit(conn, lease) is True
    assert frontier.commit(conn, lease) is False


def test_fail_is_fenced_and_retries_until_attempts_exhausted(conn):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0)
    lease = frontier.lease(conn, "w")
    stale = frontier.Lease(lease.id, lease.job_id, lease.url, lease.domain, lease.kind,
                           uuid.uuid4())
    frontier.fail(conn, stale, "boom")
    assert row(conn, lease.id)[0] == "leased"
    frontier.fail(conn, lease, "boom", host_delay=0)
    assert row(conn, lease.id)[0] == "queued"
    for _ in range(2):
        lease = frontier.lease(conn, "w")
        frontier.fail(conn, lease, "boom", host_delay=0)
    assert row(conn, lease.id)[0] == "failed"


def test_fail_cancels_instead_of_requeueing_in_a_stopped_job(conn):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0)
    lease = frontier.lease(conn, "w")
    conn.execute("UPDATE jobs SET status = 'done' WHERE id = 'j1'")
    frontier.fail(conn, lease, "boom", host_delay=0)
    assert row(conn, lease.id)[0] == "cancelled"


def test_claim_domain_once(conn, _schema_ready):
    make_job(conn)
    barrier = threading.Barrier(2)
    results = []

    def racer():
        with connect(_schema_ready) as c:
            barrier.wait()
            results.append(
                frontier.claim_domain(c, "j1", "a.com", 1, "https://s.com/", "ev", 0.5)
            )

    threads = [threading.Thread(target=racer) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == [False, True]
    assert conn.execute("SELECT status FROM domains").fetchall() == [("candidate",)]


def test_add_relevant_inlink(conn):
    make_job(conn)
    frontier.claim_domain(conn, "j1", "a.com", 1, None, None, 0.5)
    frontier.add_relevant_inlink(conn, "j1", "a.com")
    frontier.add_relevant_inlink(conn, "j1", "a.com")
    assert conn.execute("SELECT inlinks_relevant FROM domains").fetchone() == (2,)


def test_concurrent_lease_no_double(conn, _schema_ready):
    make_job(conn)
    total = 200
    for i in range(total):
        frontier.enqueue(conn, "j1", f"https://h{i}.com/", f"h{i}.com", "seed", 0.5)

    deadline = time.monotonic() + 30
    barrier = threading.Barrier(20)
    leased: list[list[int]] = [[] for _ in range(20)]
    errors: list[BaseException] = []

    def worker(n):
        try:
            with connect(_schema_ready) as c:
                barrier.wait()
                while True:
                    assert time.monotonic() < deadline, "lease loop did not finish"
                    got = frontier.lease(c, f"w{n}")
                    if got:
                        leased[n].append(got.id)
                        continue
                    # None can mean "rows are locked by peers", not "empty"
                    left = c.execute(
                        "SELECT count(*) FROM frontier WHERE state = 'queued'"
                    ).fetchone()[0]
                    if left == 0:
                        return
        except BaseException as exc:  # surfaced in the main thread
            errors.append(exc)
            barrier.abort()

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    flat = [i for ids in leased for i in ids]
    assert len(flat) == total and len(set(flat)) == total
    assert conn.execute(
        "SELECT count(*) FROM frontier WHERE state = 'leased' AND attempts = 1"
    ).fetchone() == (total,)


def test_concurrent_lease_same_host_only_one_wins(conn, _schema_ready):
    make_job(conn)
    for i in range(20):
        frontier.enqueue(conn, "j1", f"https://a.com/{i}", "a.com", "expand", 0.5)
    barrier = threading.Barrier(10)
    got: list = []
    errors: list[BaseException] = []

    def worker(n):
        try:
            with connect(_schema_ready) as c:
                barrier.wait()
                got.append(frontier.lease(c, f"w{n}"))
        except BaseException as exc:
            errors.append(exc)
            barrier.abort()

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(10)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert len([g for g in got if g]) == 1


def test_late_commit_does_not_release_another_workers_host(conn):
    make_job(conn)
    for i in (1, 2, 3):
        frontier.enqueue(conn, "j1", f"https://a.com/{i}", "a.com", "expand", 0.5)
    a = frontier.lease(conn, "A")
    expire(conn, a)
    conn.execute("UPDATE host_clock SET next_allowed_at = now() - interval '1s'")
    b = frontier.lease(conn, "B")
    assert b.url == "https://a.com/2"
    # A is not reaped yet, so its late commit is a valid result, but it must
    # not touch the host that B now holds.
    assert frontier.commit(conn, a, host_delay=0) is True
    assert frontier.lease(conn, "C") is None
    assert frontier.commit(conn, b, host_delay=0) is True
    assert frontier.lease(conn, "C").url == "https://a.com/3"


def test_hot_host_does_not_hide_other_hosts(conn, _schema_ready):
    make_job(conn)
    for i in range(20):
        frontier.enqueue(conn, "j1", f"https://a.com/{i}", "a.com", "expand", 1.0)
    frontier.enqueue(conn, "j1", "https://b.com/", "b.com", "expand", 0.1)
    with connect(_schema_ready) as peer, peer.transaction():
        # a peer is mid-lease on a.com: its advisory lock is held
        peer.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext('a.com'))",
            (frontier.HOST_LOCK_NAMESPACE,),
        )
        assert frontier.lease(conn, "w").url == "https://b.com/"


def test_concurrent_reap_vs_commit_exactly_one_wins(conn, _schema_ready):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 1.0)
    lease = frontier.lease(conn, "w")
    expire(conn, lease)
    barrier = threading.Barrier(2)
    out: dict = {}
    errors: list[BaseException] = []

    def run(name, fn):
        try:
            with connect(_schema_ready) as c:
                barrier.wait()
                out[name] = fn(c)
        except BaseException as exc:
            errors.append(exc)
            barrier.abort()

    threads = [
        threading.Thread(target=run, args=("reap", frontier.reap)),
        threading.Thread(target=run, args=("commit", lambda c: frontier.commit(c, lease))),
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert (out["reap"] == 1) != out["commit"]
    assert row(conn, lease.id)[0] == ("queued" if out["reap"] == 1 else "done")


def test_stale_candidate_is_skipped_and_its_host_freed(conn, monkeypatch):
    make_job(conn)
    frontier.enqueue(conn, "j1", "https://a.com/", "a.com", "seed", 0.9)
    frontier.enqueue(conn, "j1", "https://b.com/", "b.com", "seed", 0.1)
    taken = frontier.lease(conn, "peer")
    assert taken.url == "https://a.com/"
    conn.execute("UPDATE host_clock SET next_allowed_at = now() - interval '1s'")
    # Simulate the race window: the candidate step still returns the row the
    # peer has since leased.
    monkeypatch.setattr(
        frontier,
        "_CANDIDATES",
        "SELECT id, job_id, url, domain, kind FROM frontier ORDER BY id LIMIT %s",
    )
    got = frontier.lease(conn, "w")
    assert got.url == "https://b.com/"
    assert row(conn, taken.id)[:3] == ("leased", 1, taken.token)
    holders = dict(conn.execute("SELECT host, holder FROM host_clock").fetchall())
    assert holders["a.com"] is None


def test_hot_host_held_by_live_lease_does_not_hide_other_hosts(conn):
    make_job(conn)
    for i in range(20):
        frontier.enqueue(conn, "j1", f"https://a.com/{i}", "a.com", "expand", 1.0)
    frontier.enqueue(conn, "j1", "https://b.com/", "b.com", "expand", 0.1)
    assert frontier.lease(conn, "w1").domain == "a.com"
    assert frontier.lease(conn, "w2").url == "https://b.com/"
    assert frontier.lease(conn, "w3") is None
