"""Run one benchmark job end to end and dump its raw results.

    python -m bench.run --vertical coffee --mode priority|fifo|chaos [--pages 2000] [--usd 2]

Creates the job straight in the bench database (--database-url, else
BENCH_DATABASE_URL, else postgresql:///seedcrawl_bench; created with the
schema if missing), starts `python -m seedcrawl.worker` on that database,
waits until the job has settled, stops the workers and writes
bench/results/<YYYY-MM-DD>/<vertical>-<mode>/: job.json, run.json,
domains.jsonl, curve.jsonl, events.jsonl, fetch_log.jsonl, frontier.jsonl and
the workers' log. `chaos` is a priority job crawled with the worker
supervisor's --chaos kills.

Runs one job at a time. Refuses to start if the database has another job
queued or running, if the job's usd budget could push today's spend past the
daily cap, or if the git tree has uncommitted changes (unless --allow-dirty).
"""

import argparse
import json
import os
import re
import shutil
import signal
import socket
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
from seedcrawl.crawl import CrawlSettings
from seedcrawl.db import apply_schema, connect
from seedcrawl.jobs import Budget, create_job
from seedcrawl.worker import DEFAULT_CHAOS_INTERVAL_SECONDS, DEFAULT_CONCURRENCY

from bench.runs import MODES, REPO_DIR, RESULTS_DIR, load_vertical, settings

DEFAULT_DATABASE_URL = "postgresql:///seedcrawl_bench"
POSTGRES_BIN = Path("/opt/homebrew/opt/postgresql@17/bin")
POLL_SECONDS = 2.0
# Past the job's own minute budget, the time allowed for in-flight leases to
# finish or expire before the job settles.
SETTLE_MARGIN_SECONDS = 600
# Leases in flight when a job stops can still be charged (seedcrawl/budget.py),
# so a run must leave this much room under the daily cap.
IN_FLIGHT_MARGIN_USD = Decimal("0.05")
STOP_TIMEOUT_SECONDS = 60
WORKER_LOG = "workers.log"
# A supervisor log line for one chaos kill (format from seedcrawl.worker.configure_logging).
# The logger is `__main__` under `python -m seedcrawl.worker`, so its name is not pinned.
KILL_LINE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d{3} \d+ \S+ WARNING "
    r"chaos: sent SIGKILL to worker process \d+$"
)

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


def main(argv: list[str] | None = None) -> Path:
    args = _parse(argv)
    vertical = load_vertical(args.vertical)
    commit, dirty = git_state()
    if dirty and not args.allow_dirty:
        raise BenchError("the git tree has uncommitted changes; commit them or pass --allow-dirty")
    started = datetime.now(UTC)
    out_dir = RESULTS_DIR / started.strftime("%Y-%m-%d") / f"{args.vertical}-{args.mode}"
    if out_dir.exists():
        raise BenchError(f"{out_dir} already exists")
    partial = out_dir.with_name(f".{out_dir.name}.partial")
    cap = daily_cap()

    ensure_database(args.database_url)
    with connect(args.database_url) as conn:
        _refuse_if_busy(conn)
        _refuse_if_over_cap(conn, Decimal(args.usd), cap)
        job_id = create_job(
            conn, None, vertical["seeds"], vertical["looking_for"],
            Budget(args.pages, Decimal(args.usd), args.minutes),
            mode="fifo" if args.mode == "fifo" else "priority",
        )
        print(f"job {job_id}: {args.vertical} {args.mode}, writing to {out_dir}", flush=True)
        workers = None
        try:
            shutil.rmtree(partial, ignore_errors=True)
            partial.mkdir(parents=True)
            workers = _start_workers(args, partial / WORKER_LOG)
            _wait_until_settled(conn, job_id, workers, settle_timeout(args))
            time.sleep(CrawlSettings().janitor_interval)
        except BaseException:
            stop_job(conn, job_id, "stopped", "bench_aborted")
            raise
        finally:
            if workers is not None:
                _stop_workers(workers)
        job_window = _job_window(conn, job_id)
        log = scrub_log((partial / WORKER_LOG).read_text())
        (partial / WORKER_LOG).write_text(log)
        meta = {
            "command": " ".join(["python -m bench.run", *(sys.argv[1:] if argv is None else argv)]),
            "git_commit": commit,
            "git_dirty": dirty,
            "started_at": started.isoformat(),
            "ended_at": datetime.now(UTC).isoformat(),
            "kills": count_kills(log, *job_window),
            "daily_usd_cap": str(cap),
            "tuning_set": bool(vertical.get("tuning_set")),
            **_settings(args),
        }
        dump_job(conn, job_id, partial, meta)
    partial.rename(out_dir)
    print(f"done: {out_dir}")
    return out_dir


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
    parser.add_argument("--allow-dirty", action="store_true", help="run even with uncommitted changes")
    return parser.parse_args(argv)


def git_state() -> tuple[str, bool | None]:
    """The commit and whether tracked files have uncommitted changes.

    Best effort: if git cannot answer, the run goes ahead and both are
    recorded as unknown.
    """
    try:
        commit = _git("rev-parse", "HEAD")
        dirty = bool(_git("status", "--porcelain", "--untracked-files=no"))
    except (OSError, subprocess.CalledProcessError):
        return "unknown", None
    return commit, dirty


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO_DIR, capture_output=True, text=True, check=True).stdout.strip()


def daily_cap() -> Decimal:
    return settings().daily_usd_cap


def settle_timeout(args: argparse.Namespace) -> float:
    return args.minutes * 60 + SETTLE_MARGIN_SECONDS


def worker_command(args: argparse.Namespace) -> list[str]:
    command = [sys.executable, "-m", "seedcrawl.worker",
               "--workers", str(args.workers), "--concurrency", str(args.concurrency)]
    if args.mode == "chaos":
        command += ["--chaos", "--chaos-interval", str(args.chaos_interval)]
    return command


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


def _refuse_if_over_cap(conn: psycopg.Connection, usd: Decimal, cap: Decimal) -> None:
    """A run stopped by the daily cap would measure the cap, not the crawler.

    The run's usd budget plus a margin for spend still in flight when the
    job stops must fit under the cap.
    """
    spent = conn.execute(
        "SELECT COALESCE((SELECT usd FROM spend_daily WHERE day = (now() AT TIME ZONE 'utc')::date), 0)"
    ).fetchone()[0]
    if spent + usd > cap - IN_FLIGHT_MARGIN_USD:
        raise BenchError(
            f"today's spend ${spent} plus this run's ${usd} and a ${IN_FLIGHT_MARGIN_USD} in-flight margin"
            f" would pass the daily cap of ${cap}"
        )


def _start_workers(args: argparse.Namespace, log_path: Path) -> subprocess.Popen:
    with log_path.open("w") as log:
        return subprocess.Popen(
            worker_command(args), cwd=REPO_DIR, env={**os.environ, "DATABASE_URL": args.database_url},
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


def _job_window(conn: psycopg.Connection, job_id: str) -> tuple[datetime | None, datetime | None]:
    return conn.execute(
        "SELECT started_at, COALESCE(settled_at, finished_at) FROM jobs WHERE id = %s", (job_id,)
    ).fetchone()


def count_kills(log: str, start: datetime | None, end: datetime | None) -> int:
    """Chaos kills the supervisor logged while the job ran (start to settle).

    Log times are local wall-clock times; the window is timezone-aware.
    Whole seconds are compared, so the window is widened to whole seconds.
    """
    if start is None or end is None:
        return 0
    first, last = start.replace(microsecond=0), end.replace(microsecond=0)
    kills = 0
    for line in log.splitlines():
        match = KILL_LINE.match(line)
        if match and first <= datetime.fromisoformat(match.group(1)).astimezone() <= last:
            kills += 1
    return kills


def scrub_log(log: str) -> str:
    """Take the machine's hostname and home directory out of a log before it is committed."""
    return log.replace(str(Path.home()), "~").replace(socket.gethostname(), "host")


def worker_labels(fetch_log: list[dict]) -> list[dict]:
    """Replace worker ids (hostname-pid-loop) with stable labels (worker-N-loop).

    N numbers worker processes in the order they first appear.
    """
    processes: dict[str, int] = {}
    labelled = []
    for row in fetch_log:
        worker_id = row.get("worker_id")
        if worker_id:
            process, _, loop = worker_id.rpartition("-")
            number = processes.setdefault(process, len(processes) + 1)
            row = {**row, "worker_id": f"worker-{number}-{loop}"}
        labelled.append(row)
    return labelled


def _settings(args: argparse.Namespace) -> dict:
    return {
        "vertical": args.vertical,
        "mode": args.mode,
        "budget": {"pages": args.pages, "usd": args.usd, "minutes": args.minutes},
        "workers": args.workers,
        "concurrency": args.concurrency,
        "chaos_interval_seconds": args.chaos_interval if args.mode == "chaos" else None,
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
            if filename == "fetch_log.jsonl":
                rows = worker_labels(rows)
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
