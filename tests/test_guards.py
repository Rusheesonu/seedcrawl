"""The event stream limiter on its own: its counts must survive releases from two threads."""

import threading

from seedcrawl.guards import StreamLimiter


def test_a_slot_is_freed_once_however_often_and_from_wherever_it_is_released():
    limiter = StreamLimiter(total_limit=2, per_job_limit=2)
    first, second = limiter.acquire("job"), limiter.acquire("job")
    assert limiter.acquire("job") is None

    start = threading.Barrier(8)

    def release_first():
        start.wait()
        first()

    threads = [threading.Thread(target=release_first) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert limiter.per_job["job"] == 1
    second()
    second()
    assert limiter.per_job["job"] == 0
    assert limiter.acquire("job") is not None


def test_limits_hold_per_job_and_in_total():
    limiter = StreamLimiter(total_limit=3, per_job_limit=2)
    assert limiter.acquire("a") and limiter.acquire("a")
    assert limiter.acquire("a") is None
    assert limiter.acquire("b")
    assert limiter.acquire("c") is None
