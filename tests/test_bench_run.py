import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

import bench.run as bench_run
from bench.metrics import Recall, chaos, known_targets, quality
from bench.run import BenchError, count_kills, dump_job, git_state, scrub_log, worker_labels
from bench.runs import load_run
from seedcrawl import frontier
from seedcrawl.config import Settings
from seedcrawl.db import emit_event
from seedcrawl.jobs import Budget, create_job

TEST_DB = Settings(_env_file=None).test_database_url
KILL = "{} 4242 __main__ WARNING chaos: sent SIGKILL to worker process 101"

SETTLE_THEN_WAIT = """
import os, time, psycopg
with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
    conn.execute(
        "UPDATE jobs SET status = 'done', stop_reason = 'frontier_empty', started_at = now(),"
        " finished_at = now(), settled_at = now()"
    )
print("2020-01-01 00:00:00,000 1 __main__ WARNING chaos: sent SIGKILL to worker process 2")
print(os.path.expanduser("~") + "/somewhere", flush=True)
time.sleep(60)
"""


def test_dump_writes_every_raw_file_the_report_reads(conn, tmp_path):
    job_id = create_job(conn, None, ["https://seed.com/list"], "coffee roasters", Budget(100, Decimal("1"), 5))
    conn.execute(
        """
        UPDATE jobs SET status = 'done', stop_reason = 'frontier_empty', pages_fetched = 7,
               usd_spent = 0.25, started_at = now() - interval '90 seconds',
               finished_at = now(), settled_at = now()
        WHERE id = %s
        """,
        (job_id,),
    )
    frontier.claim_domain(conn, job_id, "roaster.com", 1, "https://seed.com/list", "beans", 0.5)
    conn.execute("UPDATE domains SET status = 'relevant' WHERE domain = 'roaster.com'")
    conn.execute(
        "INSERT INTO fetch_log (job_id, url, worker_id, lease_token, committed)"
        " VALUES (%s, 'https://seed.com/list', 'my-laptop.local-4242-3', gen_random_uuid(), true)",
        (job_id,),
    )
    emit_event(conn, job_id, "curve", {"pages": 50, "relevant": 1})
    emit_event(conn, job_id, "domain_judged", {"domain": "roaster.com", "status": "relevant"})
    out = tmp_path / "2026-12-14" / "coffee-priority"

    dump_job(conn, job_id, out, {"kills": 0})
    run = load_run(out)

    assert run.job["id"] == job_id
    targets = known_targets({"seeds": ["https://seed.com/list"], "known": ["roaster.com", "seed.com"]}, None)
    assert quality(run, targets).relevant == 1
    assert quality(run, targets).recall == Recall(found=1, known=1)
    assert quality(run, targets).wall_seconds == 90
    assert run.curve == [{"pages": 50, "relevant": 1, "at": run.curve[0]["at"]}]
    assert [(row["kind"], row["domain"]) for row in run.frontier] == [("seed", "seed.com")]
    assert run.fetch_log[0]["worker_id"] == "worker-1-3"
    assert {d["domain"] for d in run.domains} == {"seed.com", "roaster.com"}
    assert chaos(run).repeat_requests == 0


def test_count_kills_counts_only_supervisor_lines_inside_the_job_window():
    start = datetime(2026, 12, 14, 10, 0, 0, 500000).astimezone()
    end = datetime(2026, 12, 14, 10, 5, 0).astimezone()
    log = "\n".join([
        KILL.format("2026-12-14 09:59:59,900"),
        KILL.format("2026-12-14 10:00:00,700"),
        KILL.format("2026-12-14 10:04:59,000"),
        "2026-12-14 10:01:00,000 4242 seedcrawl.crawl INFO saw 'chaos: sent SIGKILL to worker process 5'",
        "x 2026-12-14 10:01:00,000 4242 __main__ WARNING chaos: sent SIGKILL to worker process 5",
        KILL.format("2026-12-14 10:05:01,000"),
        "2026-12-14 10:02:00,000 4242 seedcrawl.worker WARNING worker process 101 exited with code -9",
    ])

    assert count_kills(log, start, end) == 2
    assert count_kills(log, None, end) == 0


def test_count_kills_reads_a_real_chaos_supervisor_log(conn, tmp_path):
    """Run the real supervisor with chaos on a private database with no jobs, then count its kills."""
    env = {**os.environ, "DATABASE_URL": TEST_DB, "ANTHROPIC_API_KEY": "dummy-key-for-tests"}
    start = datetime.now().astimezone()
    supervisor = subprocess.Popen(
        [sys.executable, "-m", "seedcrawl.worker", "--workers", "1", "--concurrency", "1",
         "--chaos", "--chaos-interval", "1"],
        cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    time.sleep(4.5)
    supervisor.send_signal(signal.SIGTERM)
    log, _ = supervisor.communicate(timeout=60)
    end = datetime.now().astimezone()

    reported = log.count("chaos: sent SIGKILL to worker process")
    assert reported >= 2, log
    assert count_kills(log, start, end) == reported


def test_worker_labels_hide_hostnames_and_stay_stable():
    rows = [{"worker_id": "a-b.local-11-0"}, {"worker_id": "a-b.local-12-3"},
            {"worker_id": "a-b.local-11-5"}, {"worker_id": None}]

    assert [row["worker_id"] for row in worker_labels(rows)] == ["worker-1-0", "worker-2-3", "worker-1-5", None]


def test_scrub_log_removes_home_directory():
    assert scrub_log(f"File {Path.home()}/x.py") == "File ~/x.py"


def test_git_failure_is_recorded_as_unknown(monkeypatch):
    def broken(*args):
        raise subprocess.CalledProcessError(128, ["git", *args])

    monkeypatch.setattr(bench_run, "_git", broken)

    assert git_state() == ("unknown", None)


@pytest.fixture
def stubbed(conn, tmp_path, monkeypatch):
    """bench.run with its results folder, cap and worker command replaced."""
    monkeypatch.setattr(bench_run, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(bench_run, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(bench_run, "daily_cap", lambda: Decimal("10"))
    monkeypatch.setattr(bench_run, "git_state", lambda: ("abc123", False))

    def use_worker(script: str) -> None:
        monkeypatch.setattr(bench_run, "worker_command", lambda args: [sys.executable, "-c", script])

    return use_worker


def run_bench(*extra: str) -> Path:
    return bench_run.main(["--vertical", "coffee", "--mode", "chaos", "--pages", "10", "--usd", "1",
                           "--database-url", TEST_DB, *extra])


def job_rows(conn):
    return conn.execute("SELECT status, stop_reason FROM jobs").fetchall()


def test_a_settled_job_is_dumped_and_renamed_into_place(stubbed, conn):
    stubbed(SETTLE_THEN_WAIT)

    out = run_bench()

    meta = json.loads((out / "run.json").read_text())
    assert out.name == "coffee-chaos"
    assert not list(out.parent.glob(".*"))
    assert (meta["git_commit"], meta["git_dirty"], meta["kills"]) == ("abc123", False, 0)
    assert (meta["tuning_set"], meta["daily_usd_cap"]) == (False, "10")
    log = (out / "workers.log").read_text()
    assert "~/somewhere" in log and str(Path.home()) not in log
    assert job_rows(conn) == [("done", "frontier_empty")]


def test_refuses_when_another_job_is_running(stubbed, conn):
    create_job(conn, None, ["https://seed.com/"], "x", Budget(10, Decimal("1"), 5))
    stubbed("raise SystemExit('must not start')")

    with pytest.raises(BenchError, match="already queued or running"):
        run_bench()
    assert len(job_rows(conn)) == 1


def test_refuses_when_the_run_could_pass_the_daily_cap(stubbed, conn):
    # 9.00 + 1.00 fits under the 10.00 cap, but not with the in-flight margin.
    conn.execute("INSERT INTO spend_daily (day, usd) VALUES ((now() AT TIME ZONE 'utc')::date, 9.0)")
    stubbed("raise SystemExit('must not start')")

    with pytest.raises(BenchError, match="daily cap"):
        run_bench()
    assert job_rows(conn) == []


def test_refuses_a_dirty_tree_unless_allowed(stubbed, conn, monkeypatch):
    monkeypatch.setattr(bench_run, "git_state", lambda: ("abc123", True))
    stubbed("raise SystemExit('must not start')")

    with pytest.raises(BenchError, match="uncommitted"):
        run_bench()
    assert job_rows(conn) == []


def test_workers_that_exit_early_abort_the_job(stubbed, conn):
    stubbed("raise SystemExit(3)")

    with pytest.raises(BenchError, match="exited with code 3"):
        run_bench()
    assert job_rows(conn) == [("stopped", "bench_aborted")]


def test_a_job_that_never_settles_is_aborted(stubbed, conn, monkeypatch):
    monkeypatch.setattr(bench_run, "settle_timeout", lambda args: 0.3)
    stubbed("import time; time.sleep(60)")

    with pytest.raises(BenchError, match="did not settle"):
        run_bench()
    assert job_rows(conn) == [("stopped", "bench_aborted")]
