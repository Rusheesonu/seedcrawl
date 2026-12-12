from decimal import Decimal

from bench.metrics import chaos, quality
from bench.run import count_kills, dump_job
from bench.runs import load_run
from seedcrawl import frontier
from seedcrawl.db import emit_event
from seedcrawl.jobs import Budget, create_job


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
        "INSERT INTO fetch_log (job_id, url, lease_token, committed) VALUES (%s, 'https://seed.com/list', gen_random_uuid(), true)",
        (job_id,),
    )
    emit_event(conn, job_id, "curve", {"pages": 50, "relevant": 1})
    emit_event(conn, job_id, "domain_judged", {"domain": "roaster.com", "status": "relevant"})
    out = tmp_path / "2026-12-14" / "coffee-priority"

    dump_job(conn, job_id, out, {"kills": 0})
    run = load_run(out)

    assert run.job["id"] == job_id
    assert quality(run, ["roaster.com"]).relevant == 1
    assert quality(run, ["roaster.com"]).wall_seconds == 90
    assert run.curve == [{"pages": 50, "relevant": 1, "at": run.curve[0]["at"]}]
    assert [row["kind"] for row in run.frontier] == ["seed"]
    assert {d["domain"] for d in run.domains} == {"seed.com", "roaster.com"}
    assert chaos(run).repeat_requests == 0


def test_count_kills_reads_the_supervisor_log():
    log = (
        "2026-12-14 10:00:00 100 seedcrawl.worker WARNING chaos: sent SIGKILL to worker process 101\n"
        "2026-12-14 10:00:01 100 seedcrawl.worker WARNING worker process 101 exited with code -9\n"
        "2026-12-14 10:00:20 100 seedcrawl.worker WARNING chaos: sent SIGKILL to worker process 102\n"
    )

    assert count_kills(log) == 2
