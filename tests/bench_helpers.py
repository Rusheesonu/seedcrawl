"""Writing small synthetic benchmark runs in the layout bench/run.py dumps."""

import json
from pathlib import Path


def write_run(
    results_dir: Path,
    date: str,
    name: str,
    *,
    job: dict,
    domains: list[dict],
    curve: list[dict] = (),
    events: list[dict] = (),
    fetch_log: list[dict] = (),
    frontier: list[dict] = (),
    meta: dict | None = None,
) -> Path:
    path = results_dir / date / name
    path.mkdir(parents=True)
    (path / "job.json").write_text(json.dumps(job))
    (path / "run.json").write_text(json.dumps(meta or {}))
    for filename, rows in [
        ("domains.jsonl", domains),
        ("curve.jsonl", curve),
        ("events.jsonl", events),
        ("fetch_log.jsonl", fetch_log),
        ("frontier.jsonl", frontier),
    ]:
        (path / filename).write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def job_row(
    pages: int,
    usd: str,
    start: str,
    end: str,
    stop_reason: str,
    settled: bool = True,
    job_id: str = "job-1",
    seeds: list[str] = (),
) -> dict:
    return {
        "id": job_id,
        "seeds": list(seeds),
        "pages_fetched": pages,
        "usd_spent": usd,
        "started_at": start,
        "finished_at": end,
        "settled_at": end if settled else None,
        "stop_reason": stop_reason,
    }


def domain(name: str, status: str, hops: int, found_from: str | None = None, reason: str = "") -> dict:
    return {"domain": name, "status": status, "hops": hops, "reason": reason, "found_from": found_from}
