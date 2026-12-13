"""Reading benchmark runs and verticals from disk.

A run lives in bench/results/<YYYY-MM-DD>/<vertical>-<mode>/ and holds the raw
rows dumped by bench/run.py. Everything the report prints is computed from
these files, never from a live database.
"""

import json
from dataclasses import dataclass
from pathlib import Path

import yaml

from seedcrawl.config import Settings

BENCH_DIR = Path(__file__).resolve().parent
REPO_DIR = BENCH_DIR.parent
RESULTS_DIR = BENCH_DIR / "results"
VERTICALS_DIR = BENCH_DIR / "verticals"
PRECISION_DIR = BENCH_DIR / "precision"
# Runs of the held-out tuning vertical live here, never in the report.
TUNING_DIR_NAME = "tuning"

MODES = ("priority", "fifo", "chaos")


@dataclass
class Run:
    vertical: str
    mode: str
    date: str
    path: Path
    job: dict
    meta: dict
    domains: list[dict]
    curve: list[dict]
    events: list[dict]
    fetch_log: list[dict]
    frontier: list[dict]


def read_jsonl(path: Path) -> list[dict]:
    with path.open() as lines:
        return [json.loads(line) for line in lines if line.strip()]


def load_run(path: Path) -> Run:
    vertical, mode = split_run_name(path.name)
    return Run(
        vertical=vertical,
        mode=mode,
        date=path.parent.name,
        path=path,
        job=json.loads((path / "job.json").read_text()),
        meta=json.loads((path / "run.json").read_text()),
        domains=read_jsonl(path / "domains.jsonl"),
        curve=read_jsonl(path / "curve.jsonl"),
        events=read_jsonl(path / "events.jsonl"),
        fetch_log=read_jsonl(path / "fetch_log.jsonl"),
        frontier=read_jsonl(path / "frontier.jsonl"),
    )


def split_run_name(name: str) -> tuple[str, str]:
    """'venues_austin-priority' -> ('venues_austin', 'priority')."""
    vertical, _, mode = name.rpartition("-")
    if not vertical or mode not in MODES:
        raise ValueError(f"not a run folder name: {name!r}")
    return vertical, mode


def latest_runs(results_dir: Path) -> dict[tuple[str, str], Path]:
    """The newest run folder for each (vertical, mode); dates sort as text."""
    latest: dict[tuple[str, str], Path] = {}
    if not results_dir.is_dir():
        return latest
    for day in sorted(p for p in results_dir.iterdir() if p.is_dir() and p.name != TUNING_DIR_NAME):
        # Unfinished runs are written to a hidden folder and renamed when complete.
        finished = (p for p in day.iterdir() if not p.name.startswith(".") and (p / "job.json").is_file())
        for run_dir in sorted(finished):
            latest[split_run_name(run_dir.name)] = run_dir
    return latest


def settings() -> Settings:
    """Settings read the way the workers read them.

    bench/run.py starts the workers in the repo root, where Settings finds
    .env; reading .env from the repo root here too means the harness sees the
    same daily cap and user agent from whatever directory it is run.
    """
    return Settings(_env_file=REPO_DIR / ".env")


def load_vertical(name: str, verticals_dir: Path = VERTICALS_DIR) -> dict:
    return yaml.safe_load((verticals_dir / f"{name}.yaml").read_text())


def discovered_relevant(run: Run) -> list[dict]:
    """Domains judged relevant that the crawl found itself (seed domains have hops 0)."""
    return [d for d in run.domains if d["status"] == "relevant" and d["hops"] >= 1]
