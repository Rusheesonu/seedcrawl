"""Run one benchmark job end to end and dump its raw results.

    python -m bench.run --vertical coffee --mode priority|fifo|chaos [--pages 2000] [--usd 2]

Creates the job straight in the bench database (--database-url, else
BENCH_DATABASE_URL, else postgresql:///seedcrawl_bench; created with the
schema if missing), starts `python -m seedcrawl.worker` on that database, waits until the job has settled, stops
the workers and writes bench/results/<YYYY-MM-DD>/<vertical>-<mode>/:
job.json, run.json, domains.jsonl, curve.jsonl, events.jsonl,
fetch_log.jsonl, frontier.jsonl and the workers' log. `chaos` is a priority
job crawled with the worker supervisor's --chaos kills. Runs one job at a
time and refuses to start if the database has another job queued or running.
"""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from seedcrawl import config
from seedcrawl.budget import stop_job
from seedcrawl.db import apply_schema, connect
from seedcrawl.jobs import Budget, create_job
from seedcrawl.worker import DEFAULT_CHAOS_INTERVAL_SECONDS, DEFAULT_CONCURRENCY

from bench.runs import MODES, RESULTS_DIR, load_vertical

REPO_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATABASE_URL = "postgresql:///seedcrawl_bench"
POSTGRES_BIN = Path("/opt/homebrew/opt/postgresql@17/bin")
POLL_SECONDS = 2.0
# Past the job's own minute budget, the time allowed for in-flight leases to
# finish or expire before the job settles.
SETTLE_MARGIN_SECONDS = 600
STOP_TIMEOUT_SECONDS = 60
KILL_LINE = "chaos: sent SIGKILL to worker process"
WORKER_LOG = "workers.log"

DUMPS = {
    "domains.jsonl": """
        SELECT domain, status, priority, hops, found_from, evidence, inlinks_relevant,
               confidence, is_list, reason, first_seen, judged_at
        FROM domains WHERE job_id = %s ORDER BY first_seen, domain
    """,
    "curve.jsonl": """
        SELECT (payload->>'pages')::int AS pages, (payload->>'relevant')::int AS relevant, at
        FROM events WHERE job_id = %s AND type = 'curve' ORDER BY id
    """,
    "events.jsonl": "SELECT id, type, payload, at FROM events WHERE job_id = %s ORDER BY id",
    "fetch_log.jsonl": """
        SELECT id, url, worker_id, lease_token, started_at, status_code, committed
        FROM fetch_log WHERE job_id = %s ORDER BY id
    """,
    "frontier.jsonl": """
        SELECT id, url, domain, kind, state, attempts, priority, seq, lease_token
        FROM frontier WHERE job_id = %s ORDER BY id
    """,
}


class BenchError(RuntimeError):
    pass


def main(argv: list[str] | None = None) -> None:
    args = _parse(argv)
    vertical = load_vertical(args.vertical)
    started = datetime.now(UTC)
    out_dir = RESULTS_DIR / started.strftime("%Y-%m-%d") / f"{args.vertical}-{args.mode}"
    if out_dir.exists():
        raise BenchError(f"{out_dir} already exists")

    ensure_database(args.database_url)
    with connect(args.database_url) as conn:
        _refuse_if_busy(conn)
        job_id = create_job(
            conn, None, vertical["seeds"], vertical["looking_for"],
            Budget(args.pages, Decimal(args.usd), args.minutes),
            mode="fifo" if args.mode == "fifo" else "priority",
        )
        print(f"job {job_id}: {args.vertical} {args.mode}, writing to {out_dir}", flush=True)
        out_dir.mkdir(parents=True)
        log_path = out_dir / WORKER_LOG
        workers = _start_workers(args, log_path)
        try:
            _wait_until_settled(conn, job_id, workers, args.minutes * 60 + SETTLE_MARGIN_SECONDS)
        except BaseException:
            stop_job(conn, job_id, "stopped", "bench_aborted")
            raise
        finally:
            _stop_workers(workers)
        meta = _run_meta(args, argv, started, count_kills(log_path.read_text()))
        dump_job(conn, job_id, out_dir, meta)
    print(f"done: {out_dir}")


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m bench.run", description=__doc__.splitlines()[0])
    parser.add_argument("--vertical", required=True, help="name of a file in bench/verticals/")
    parser.add_argument("--mode", required=True, choices=MODES)
    parser.add_argument("--pages", type=int, default=2000)
    parser.add_argument("--usd", default="2")
    parser.add_argument("--minutes", type=int, default=config.MAX_MINUTES_PER_JOB)
    parser.add_argument("--workers", type=int, default=2, help="worker processes")
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY, help="lease loops per process")
    parser.add_argument("--chaos-interval", type=float, default=DEFAULT_CHAOS_INTERVAL_SECONDS)
    parser.add_argument(
        "--database-url", default=os.environ.get("BENCH_DATABASE_URL", DEFAULT_DATABASE_URL)
    )
    return parser.parse_args(argv)


def ensure_database(url: str) -> None:
    """Create the bench database if it is missing, and apply the schema (idempotent)."""
    try:
        connect(url).close()
    except psycopg.OperationalError as exc:
        if "does not exist" not in str(exc):
            raise
        createdb = shutil.which("createdb") or str(POSTGRES_BIN / "createdb")
        subprocess.run([createdb, conninfo_to_dict(url)["dbname"]], check=True)
    with connect(url) as conn:
        apply_schema(conn)


def _refuse_if_busy(conn: psycopg.Connection) -> None:
    busy = conn.execute("SELECT count(*) FROM jobs WHERE status IN ('queued', 'running')").fetchone()[0]
    if busy:
        raise BenchError(f"{busy} job(s) already queued or running in this database; runs go one at a time")


def _start_workers(args: argparse.Namespace, log_path: Path) -> subprocess.Popen:
    command = [sys.executable, "-m", "seedcrawl.worker",
               "--workers", str(args.workers), "--concurrency", str(args.concurrency)]
    if args.mode == "chaos":
        command += ["--chaos", "--chaos-interval", str(args.chaos_interval)]
    with log_path.open("w") as log:
        return subprocess.Popen(
            command, cwd=REPO_DIR, env={**os.environ, "DATABASE_URL": args.database_url},
            stdout=log, stderr=subprocess.STDOUT,
        )


def _wait_until_settled(conn: psycopg.Connection, job_id: str, workers: subprocess.Popen, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, pages, settled = conn.execute(
            "SELECT status, pages_fetched, settled_at IS NOT NULL FROM jobs WHERE id = %s", (job_id,)
        ).fetchone()
        if settled:
            return
        if workers.poll() is not None:
            raise BenchError(f"workers exited with code {workers.returncode}; see {WORKER_LOG}")
        print(f"  {status}, {pages} pages", flush=True)
        time.sleep(POLL_SECONDS)
    raise BenchError(f"job {job_id} did not settle within {timeout:.0f}s")


def _stop_workers(workers: subprocess.Popen) -> None:
    if workers.poll() is not None:
        return
    workers.send_signal(signal.SIGTERM)
    try:
        workers.wait(STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        workers.kill()
        workers.wait()


def count_kills(log: str) -> int:
    return sum(KILL_LINE in line for line in log.splitlines())


def _run_meta(args: argparse.Namespace, argv: list[str] | None, started: datetime, kills: int) -> dict:
    return {
        "command": " ".join(["python -m bench.run", *(sys.argv[1:] if argv is None else argv)]),
        "git_commit": _git("rev-parse", "HEAD"),
        "git_dirty": bool(_git("status", "--porcelain", "--untracked-files=no")),
        "started_at": started.isoformat(),
        "ended_at": datetime.now(UTC).isoformat(),
        "vertical": args.vertical,
        "mode": args.mode,
        "budget": {"pages": args.pages, "usd": args.usd, "minutes": args.minutes},
        "workers": args.workers,
        "concurrency": args.concurrency,
        "chaos_interval_seconds": args.chaos_interval if args.mode == "chaos" else None,
        "kills": kills,
        "model": config.JUDGE_MODEL,
        "prices_usd_per_mtok": {
            "input": config.HAIKU_INPUT_USD_PER_MTOK,
            "output": config.HAIKU_OUTPUT_USD_PER_MTOK,
            "cache_write_5m": config.HAIKU_CACHE_WRITE_5M_USD_PER_MTOK,
            "cache_write_1h": config.HAIKU_CACHE_WRITE_1H_USD_PER_MTOK,
            "cache_read": config.HAIKU_CACHE_READ_USD_PER_MTOK,
        },
        "crawl": {
            "host_delay_seconds": config.HOST_DELAY_SECONDS,
            "max_pages_per_domain": config.MAX_PAGES_PER_DOMAIN,
            "max_hops": config.MAX_HOPS,
            "priority_weights": {"anchor": config.W_ANCHOR, "parent": config.W_PARENT,
                                 "inlink": config.W_INLINK, "hops": config.W_HOPS},
        },
    }


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO_DIR, capture_output=True, text=True, check=True).stdout.strip()


def dump_job(conn: psycopg.Connection, job_id: str, out_dir: Path, meta: dict) -> None:
    """Write the job row, its raw rows and the run's metadata to out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with conn.cursor(row_factory=dict_row) as cur:
        job = cur.execute(
            """
            SELECT id, looking_for, terms, seeds, mode, budget_pages, budget_usd, budget_minutes,
                   status, stop_reason, pages_fetched, usd_spent, created_at, started_at,
                   finished_at, settled_at
            FROM jobs WHERE id = %s
            """,
            (job_id,),
        ).fetchone()
        (out_dir / "job.json").write_text(_json(job, indent=2) + "\n")
        for filename, query in DUMPS.items():
            rows = cur.execute(query, (job_id,)).fetchall()
            (out_dir / filename).write_text("".join(_json(row) + "\n" for row in rows))
    (out_dir / "run.json").write_text(_json(meta, indent=2) + "\n")


def _json(value, indent: int | None = None) -> str:
    return json.dumps(value, indent=indent, default=_plain)


def _plain(value) -> str:
    """Timestamps as ISO 8601; Decimals and UUIDs as their exact text."""
    return value.isoformat() if isinstance(value, datetime) else str(value)


if __name__ == "__main__":
    try:
        main()
    except BenchError as exc:
        sys.exit(f"bench: {exc}")
