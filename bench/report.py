"""Build the benchmark report from committed raw results.

    python -m bench.report

Reads the latest run of each vertical and mode under bench/results/, the
hand-filled precision samples under bench/precision/ and the known lists in
bench/verticals/, and writes bench/RESULTS.md, bench/results.json (the same
numbers as data) and bench/curves.png. Nothing here is typed by hand.
"""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from bench.metrics import Precision, Quality, chaos, precision, quality
from bench.runs import (
    BENCH_DIR,
    MODES,
    PRECISION_DIR,
    RESULTS_DIR,
    VERTICALS_DIR,
    Run,
    discovered_relevant,
    latest_runs,
    load_run,
    load_vertical,
)
from bench.sample import SAMPLE_SEED

SAMPLED_MODE = "priority"
TUNED_ON = "coffee"

DISCOVERY_HEADER = [
    "Vertical", "Mode", "Run", "Pages", "Relevant found", "Relevant per 1,000 pages", "Precision",
    "Recall (known list)", "$ per relevant", "Pages per relevant", "Wall time", "Stopped by",
]
CHAOS_HEADER = [
    "Vertical", "Worker kills", "Lost URLs", "Leased, then cancelled by the stop",
    "Duplicate committed fetches", "Duplicate verdicts", "Repeat HTTP requests",
]
SETTINGS_HEADER = ["Vertical", "Mode", "Git commit", "Worker processes", "Lease loops each", "Judge model"]

NOTES = f"""\
## How these numbers are made

- Every run is one job created by `bench/run.py` and crawled by `python -m seedcrawl.worker` on a
  local Postgres. Its raw rows are in `bench/results/<date>/<vertical>-<mode>/`. This file is
  written by `bench/report.py` from those files and is not edited by hand.
- Priority weights were tuned on {TUNED_ON} only. The other verticals did not influence them.
- `fifo` is the same crawler with the same judge, block list, caps and "only relevant domains
  expand" rule; the only difference is first-in-first-out frontier order instead of priority.
  `chaos` is a priority job run while the worker supervisor SIGKILLs a random worker process
  at a fixed interval.
- Relevant found counts domains the crawl discovered and the judge marked relevant. Seed
  domains never count. Pages and spend are the job's totals once it settled, so work still in
  flight when the job stopped is included. A job marked "not settled" was dumped before that.
- Precision is checked by hand on the live site, on a random sample (seed {SAMPLE_SEED}) of relevant
  domains from the priority run, and reported as checked, with n. Sites that could not be
  read are left out. "not checked yet" means no answers are filled in; "not sampled" means no
  sample is drawn for that mode.
- Recall is the share of a hand-made list of known relevant domains (`known:` in
  `bench/verticals/<vertical>.yaml`) that the crawl found and judged relevant. Known domains
  that are seeds of the job are left out of the list.
- Chaos: lost URLs are frontier rows that were leased at least once and did not end `done`,
  leaving out rows cancelled because the job had already stopped (shown in their own column).
  Duplicate committed fetches are URLs whose fetch was committed by more than one lease.
  Duplicate verdicts are domains with more than one verdict event. Repeat HTTP requests are
  page requests beyond the first for each URL. Leases cannot rule those out after a worker is
  killed or stalls, so they are counted, not claimed as zero. Repeat-request counts cover page
  fetches only; robots.txt requests and redirect hops are not logged.
"""


def write_report(
    results_dir: Path = RESULTS_DIR,
    verticals_dir: Path = VERTICALS_DIR,
    precision_dir: Path = PRECISION_DIR,
    out_dir: Path = BENCH_DIR,
) -> None:
    runs = [load_run(path) for _, path in sorted(latest_runs(results_dir).items(), key=_run_order)]
    known = {vertical: _known(vertical, verticals_dir) for vertical in {run.vertical for run in runs}}
    discovery = [_discovery(run, known[run.vertical], precision_dir) for run in runs]
    rows = [data for data, _ in discovery]
    chaos_rows = [{"vertical": run.vertical, "date": run.date, **asdict(chaos(run))}
                  for run in runs if run.mode == "chaos"]
    curves = {run.vertical: {} for run in runs}
    for run in runs:
        curves[run.vertical][run.mode] = curve_points(run)

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "RESULTS.md").write_text(_markdown(runs, [cells for _, cells in discovery], chaos_rows))
    data = {"runs": rows, "chaos": chaos_rows, "curves": curves}
    (out_dir / "results.json").write_text(json.dumps(data, indent=2, default=str) + "\n")
    plot_curves(curves, out_dir / "curves.png")


def _run_order(item):
    (vertical, mode), _ = item
    return vertical, MODES.index(mode)


def _known(vertical: str, verticals_dir: Path) -> list[str]:
    path = verticals_dir / f"{vertical}.yaml"
    return (load_vertical(vertical, verticals_dir).get("known") or []) if path.is_file() else []


def _discovery(run: Run, known: list[str], precision_dir: Path) -> tuple[dict, list[str]]:
    """One run's discovery numbers as data, and as table cells."""
    q = quality(run, known)
    checked = precision(precision_dir / f"precision_{run.vertical}.csv") if run.mode == SAMPLED_MODE else None
    data = {
        "vertical": run.vertical,
        "mode": run.mode,
        "date": run.date,
        "pages": q.pages,
        "relevant": q.relevant,
        "relevant_per_1000_pages": q.relevant_per_1000_pages,
        "precision": asdict(checked) if checked else None,
        "recall": asdict(q.recall),
        "usd": str(q.usd),
        "usd_per_relevant": None if q.usd_per_relevant is None else str(q.usd_per_relevant),
        "pages_per_relevant": q.pages_per_relevant,
        "wall_seconds": q.wall_seconds,
        "stop_reason": q.stop_reason,
        "settled": q.settled,
    }
    return data, _discovery_cells(run, q, checked)


def _discovery_cells(run: Run, q: Quality, checked: Precision | None) -> list[str]:
    stopped = q.stop_reason or "n/a"
    return [
        run.vertical,
        run.mode,
        run.date,
        f"{q.pages:,}",
        f"{q.relevant:,}",
        _number(q.relevant_per_1000_pages, "{:.1f}"),
        _precision_cell(run.mode, checked),
        _recall_cell(q),
        _number(q.usd_per_relevant, "${:.4f}"),
        _number(q.pages_per_relevant, "{:.1f}"),
        _duration(q.wall_seconds),
        stopped if q.settled else f"{stopped} (not settled)",
    ]


def _precision_cell(mode: str, checked: Precision | None) -> str:
    if mode != SAMPLED_MODE:
        return "not sampled"
    if checked is None:
        return "not checked yet"
    return f"{checked.correct / checked.checked:.0%} (n={checked.checked})"


def _recall_cell(q: Quality) -> str:
    if not q.recall.known:
        return "no known list"
    return f"{q.recall.found}/{q.recall.known} ({q.recall.found / q.recall.known:.0%})"


def _chaos_cells(row: dict) -> list[str]:
    lost = str(row["lost_urls"])
    if row["lost_urls"]:
        lost += " (" + ", ".join(f"{state} {n}" for state, n in row["lost_by_state"].items()) + ")"
    return [
        row["vertical"],
        "n/a" if row["kills"] is None else str(row["kills"]),
        lost,
        str(row["cancelled_by_stop"]),
        str(row["duplicate_committed_fetches"]),
        str(row["duplicate_verdicts"]),
        str(row["repeat_requests"]),
    ]


def _settings_cells(run: Run) -> list[str]:
    meta = run.meta
    return [run.vertical, run.mode] + [
        str(meta.get(key, "n/a")) for key in ("git_commit", "workers", "concurrency", "model")
    ]


def _number(value, fmt: str) -> str:
    return "n/a" if value is None else fmt.format(value)


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes}m {rest:02d}s"


def _table(header: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(cells) + " |" for cells in rows]
    return "\n".join(lines) + "\n"


def _markdown(runs: list[Run], discovery_cells: list[list[str]], chaos_rows: list[dict]) -> str:
    parts = [
        "# Benchmark results\n",
        "## Discovery\n",
        _table(DISCOVERY_HEADER, discovery_cells) if discovery_cells else "No runs yet.\n",
        "## Chaos\n",
        _table(CHAOS_HEADER, [_chaos_cells(row) for row in chaos_rows]) if chaos_rows else "No chaos run yet.\n",
        "## Run settings\n",
        _table(SETTINGS_HEADER, [_settings_cells(run) for run in runs]) if runs else "No runs yet.\n",
        "![Relevant domains found against pages fetched](curves.png)\n",
        NOTES,
    ]
    return "\n".join(parts)


def curve_points(run: Run) -> list[list[int]]:
    """Discovery curve from (0, 0) to the settled totals, through the job's curve events."""
    points = [[0, 0]] + [[p["pages"], p["relevant"]] for p in run.curve]
    final = [run.job["pages_fetched"] or 0, len(discovered_relevant(run))]
    if final[0] > points[-1][0]:
        points.append(final)
    return points


def plot_curves(curves: dict[str, dict[str, list[list[int]]]], path: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    verticals = sorted(curves) or ["no runs"]
    fig, axes = plt.subplots(1, len(verticals), figsize=(5 * len(verticals), 4), squeeze=False)
    for ax, vertical in zip(axes[0], verticals):
        for mode in ("priority", "fifo"):
            points = curves.get(vertical, {}).get(mode)
            if points:
                ax.plot([p[0] for p in points], [p[1] for p in points], label=mode)
        ax.set_title(vertical)
        ax.set_xlabel("Pages fetched")
        ax.set_ylabel("Relevant domains found")
        ax.grid(alpha=0.3)
        if ax.get_legend_handles_labels()[0]:
            ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.report", description=__doc__.splitlines()[0])
    parser.parse_args(argv)
    write_report()


if __name__ == "__main__":
    main()
