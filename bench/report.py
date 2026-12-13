"""Build the benchmark report from committed raw results.

    python -m bench.report

Reads the latest run of each vertical and mode under bench/results/, the
hand-filled precision samples under bench/precision/ and the known lists in
bench/verticals/, and writes bench/RESULTS.md, bench/results.json (the same
numbers as data) and bench/curves.png. It also puts the discovery and chaos
tables into README.md, between the results markers. Nothing here is typed by
hand.
"""

import argparse
import json
import os
from dataclasses import asdict
from pathlib import Path

from bench.metrics import KnownTargets, OtherRunSample, Precision, Quality, chaos, known_targets, precision, quality
from bench.runs import (
    BENCH_DIR,
    MODES,
    PRECISION_DIR,
    REPO_DIR,
    RESULTS_DIR,
    TUNING_DIR_NAME,
    VERTICALS_DIR,
    Run,
    discovered_relevant,
    latest_runs,
    load_run,
    load_vertical,
)
from bench.sample import SAMPLE_SEED
from bench.seed_links import load_seed_links

TUNING_NOTE = (
    "I tuned the rule for extra pages of known domains on a separate vertical (tuning_scisoftware), "
    "never on the verticals reported here; its runs and log are in bench/results/tuning/."
)

SAMPLED_MODE = "priority"
NOT_CHECKED = "not checked yet"
NOT_SAMPLED = "not sampled"
OTHER_RUN = "sample from another run"

DISCOVERY_HEADER = [
    "Vertical", "Mode", "Run", "Pages", "Relevant found", "At hop 1", "At hop 2+",
    "Relevant per 1,000 pages", "Precision", "Recall, all known", "Recall, known not on a seed page",
    "$ per relevant", "Pages per relevant", "Repeat HTTP requests", "Wall time", "Stopped by",
]
CHAOS_HEADER = [
    "Vertical", "Worker kills", "Lost URLs", "Judged errors", "Failed after repeated kills",
    "Cancelled after the stop", "Duplicate committed fetches", "Duplicate verdicts", "Repeat HTTP requests",
]
SETTINGS_HEADER = [
    "Vertical", "Mode", "Git commit", "Uncommitted changes", "Budget (pages / $ / minutes)",
    "Chaos interval", "Worker processes", "Lease loops each", "Judge model",
]

CHAOS_DEFINITION = """\
every frontier row that was leased at least once and did not end `done` is in
  exactly one column. Cancelled after the stop: the job had already stopped. Failed after
  repeated kills: reaped until the attempt limit. Judged errors: a homepage that kept failing,
  whose domain got an error verdict. Lost URLs: all the others, including rows left queued in
  a stopped job. Duplicate committed fetches are URLs whose fetch was committed by more than
  one lease; duplicate verdicts are domains with more than one verdict event. Leases cannot
  rule out repeat requests after a worker is killed or stalls, so I count them rather than
  claim zero.\
"""

NOTES = f"""\
## How I made these numbers

- I run each benchmark as one job, created by `bench/run.py` and crawled by
  `python -m seedcrawl.worker` on a local Postgres. The raw rows of every run are in
  `bench/results/<date>/<vertical>-<mode>/`. `bench/report.py` writes this file from those
  rows; I do not edit it by hand.
- `fifo` is the same crawler with the same judge, block list, caps and "only relevant domains
  expand" rule; the only difference is first-in-first-out frontier order instead of priority.
  `chaos` is a priority job run while the worker supervisor SIGKILLs a random worker process
  at a fixed interval.
- Relevant found counts domains the crawl discovered and the judge marked relevant. Seed
  domains never count. Hop 1 domains were linked from a seed domain's pages; hop 2+ domains
  were reached through other discovered domains. Pages and spend are the job's totals once it
  settled, so work still in flight when the job stopped is included. A job marked "not
  settled" was dumped before that.
- I check precision by hand on the live site, on a random sample (seed {SAMPLE_SEED}) of
  relevant domains from the priority run, and report it as checked, with n. Sites I could not
  read are left out. "{NOT_CHECKED}" means a sample is drawn but no answers are filled in,
  "{NOT_SAMPLED}" means I drew no sample for that run (I sample priority runs only), and
  "{OTHER_RUN}" means the sample belongs to an older run.
- Recall is the share of a hand-made list of known relevant domains (`known:` in
  `bench/verticals/<vertical>.yaml`) that the crawl found and judged relevant. Known domains
  that are seed domains are left out. The second recall column also leaves out every known
  domain a seed page links to, as recorded once per vertical by `bench/seed_links.py` in
  `bench/verticals/<vertical>.seed_links.json`, so it shows what the crawl found beyond its
  seeds. Both denominators are the same for every run of a vertical.
- Pages counts page fetches only, so it undercounts HTTP requests: robots.txt requests and
  redirect hops are not in it. Wall time runs from the job's start to the moment it stopped;
  it leaves out the settle tail while in-flight leases finish, which pages and spend include.
- Each cell is a single run, so I have no variance to show. Some seeds, such as news front
  pages, change daily: the numbers reproduce from the raw files, not from a re-crawl. The
  search terms are generated by the model for each run and recorded in job.json as `terms`.
- Repeat HTTP requests are page requests beyond the first for each URL. They cover page
  fetches only; robots.txt requests and redirect hops are not logged.
- Chaos: {CHAOS_DEFINITION}
"""


def write_report(
    results_dir: Path = RESULTS_DIR,
    verticals_dir: Path = VERTICALS_DIR,
    precision_dir: Path = PRECISION_DIR,
    out_dir: Path = BENCH_DIR,
    readme: Path | None = None,
) -> None:
    """Write the report to out_dir and, when readme is given, its results section."""
    runs = [load_run(path) for _, path in sorted(latest_runs(results_dir).items(), key=_run_order)]
    targets = {vertical: _targets(vertical, verticals_dir) for vertical in {run.vertical for run in runs}}
    discovery = [_discovery(run, targets[run.vertical], precision_dir) for run in runs]
    chaos_rows = [{"vertical": run.vertical, "date": run.date, **asdict(chaos(run))}
                  for run in runs if run.mode == "chaos"]
    curves = {run.vertical: {} for run in runs}
    for run in runs:
        curves[run.vertical][run.mode] = curve_points(run)

    out_dir.mkdir(parents=True, exist_ok=True)
    tuning_note = TUNING_NOTE if (results_dir / TUNING_DIR_NAME / "README.md").is_file() else None
    markdown = _markdown(runs, [cells for _, cells in discovery], chaos_rows, targets, tuning_note)
    (out_dir / "RESULTS.md").write_text(markdown)
    data = {
        "runs": [data for data, _ in discovery],
        "chaos": chaos_rows,
        "curves": curves,
        "settings_differ": settings_differences(runs),
        "tuning_note": tuning_note,
        "targets": {vertical: {"known": t.known, "linked_from_seed_pages": t.linked_from_seed_pages}
                    for vertical, t in sorted(targets.items())},
    }
    (out_dir / "results.json").write_text(json.dumps(data, indent=2, default=str) + "\n")
    plot_curves(curves, out_dir / "curves.png")
    if readme is not None:
        section = _readme_section(runs, [cells for _, cells in discovery], chaos_rows, targets, curves,
                                  tuning_note, out_dir, readme.parent)
        embed_in_readme(readme, section)


def _run_order(item):
    (vertical, mode), _ = item
    return vertical, MODES.index(mode)


def _targets(vertical: str, verticals_dir: Path) -> KnownTargets:
    path = verticals_dir / f"{vertical}.yaml"
    spec = load_vertical(vertical, verticals_dir) if path.is_file() else {}
    return known_targets(spec, load_seed_links(vertical, verticals_dir))


def _precision(run: Run, precision_dir: Path) -> tuple[Precision | None, str]:
    """The run's checked precision, if any, and the table cell for it."""
    sample = precision_dir / f"precision_{run.vertical}.csv"
    if run.mode != SAMPLED_MODE or not sample.is_file():
        return None, NOT_SAMPLED
    try:
        checked = precision(sample, run.job["id"])
    except OtherRunSample:
        return None, OTHER_RUN
    if checked is None:
        return None, NOT_CHECKED
    return checked, f"{checked.correct / checked.checked:.0%} (n={checked.checked})"


def _discovery(run: Run, targets: KnownTargets, precision_dir: Path) -> tuple[dict, list[str]]:
    """One run's discovery numbers as data, and as table cells."""
    q = quality(run, targets)
    checked, precision_cell = _precision(run, precision_dir)
    data = {
        "vertical": run.vertical,
        "tuning_set": bool(run.meta.get("tuning_set")),
        "mode": run.mode,
        "date": run.date,
        "job_id": run.job.get("id"),
        "pages": q.pages,
        "relevant": q.relevant,
        "relevant_hop_1": q.relevant_hop_1,
        "relevant_hop_2_plus": q.relevant_hop_2_plus,
        "relevant_per_1000_pages": q.relevant_per_1000_pages,
        "precision": asdict(checked) if checked else None,
        "precision_status": "checked" if checked else precision_cell,
        "recall": asdict(q.recall),
        "recall_beyond_seed_pages": q.recall_beyond_seed_pages and asdict(q.recall_beyond_seed_pages),
        "usd": str(q.usd),
        "usd_per_relevant": None if q.usd_per_relevant is None else str(q.usd_per_relevant),
        "pages_per_relevant": q.pages_per_relevant,
        "repeat_requests": q.repeat_requests,
        "wall_seconds": q.wall_seconds,
        "stop_reason": q.stop_reason,
        "settled": q.settled,
    }
    return data, _discovery_cells(run, q, precision_cell)


def _vertical_cell(run: Run) -> str:
    return f"{run.vertical} (tuning set)" if run.meta.get("tuning_set") else run.vertical


def _discovery_cells(run: Run, q: Quality, precision_cell: str) -> list[str]:
    stopped = q.stop_reason or "n/a"
    return [
        _vertical_cell(run),
        run.mode,
        run.date,
        f"{q.pages:,}",
        f"{q.relevant:,}",
        f"{q.relevant_hop_1:,}",
        f"{q.relevant_hop_2_plus:,}",
        _number(q.relevant_per_1000_pages, "{:.1f}"),
        precision_cell,
        _recall_cell(q.recall),
        _recall_cell(q.recall_beyond_seed_pages),
        _number(q.usd_per_relevant, "${:.4f}"),
        _number(q.pages_per_relevant, "{:.1f}"),
        f"{q.repeat_requests:,}",
        _duration(q.wall_seconds),
        stopped if q.settled else f"{stopped} (not settled)",
    ]


def _recall_cell(recall) -> str:
    if recall is None:
        return "seed links not recorded"
    if not recall.known:
        return "no known domains"
    return f"{recall.found}/{recall.known} ({recall.found / recall.known:.0%})"


def _chaos_cells(row: dict) -> list[str]:
    lost = str(row["lost_urls"])
    if row["lost_urls"]:
        lost += " (" + ", ".join(f"{state} {n}" for state, n in row["lost_by_state"].items()) + ")"
    return [
        row["vertical"],
        "n/a" if row["kills"] is None else str(row["kills"]),
        lost,
        str(row["judged_errors"]),
        str(row["failed_after_repeated_kills"]),
        str(row["cancelled_after_stop"]),
        str(row["duplicate_committed_fetches"]),
        str(row["duplicate_verdicts"]),
        str(row["repeat_requests"]),
    ]


def _settings_cells(run: Run) -> list[str]:
    meta = run.meta
    dirty = {True: "yes", False: "no"}.get(meta.get("git_dirty"), "unknown")
    interval = meta.get("chaos_interval_seconds")
    return [
        run.vertical,
        run.mode,
        str(meta.get("git_commit", "unknown")),
        dirty,
        _budget(meta),
        "n/a" if interval is None else f"{interval:g}s",
    ] + [str(meta.get(key, "n/a")) for key in ("workers", "concurrency", "model")]


def _budget(meta: dict) -> str:
    budget = meta.get("budget")
    if not budget:
        return "unknown"
    return f"{budget['pages']:,} / ${budget['usd']} / {budget['minutes']}"


COMPARED_MODES = ("priority", "fifo")


def settings_differences(runs: list[Run]) -> dict[str, list[str]]:
    """What differs between a vertical's priority and fifo runs, for verticals where they are not like for like.

    The chaos run is not part of that comparison, so its settings are left out.
    """
    differences = {}
    compared = [run for run in runs if run.mode in COMPARED_MODES]
    for vertical in sorted({run.vertical for run in compared}):
        group = [run for run in compared if run.vertical == vertical]
        commits = {str(run.meta.get("git_commit", "unknown")) for run in group}
        budgets = {_budget(run.meta) for run in group}
        differ = [label for label, values in (("git commit", commits), ("budget", budgets)) if len(values) > 1]
        if differ:
            differences[vertical] = differ
    return differences


def _settings_warnings(runs: list[Run]) -> str:
    """One line per vertical whose runs differ in code or budget, so are not like for like."""
    return "\n".join(
        f"Warning: the {vertical} priority and fifo runs differ in {' and '.join(differ)}, so they do not compare like for like.\n"
        for vertical, differ in settings_differences(runs).items()
    )


def _seed_link_lines(targets: dict[str, KnownTargets]) -> str:
    lines = [
        f"- {vertical}: {t.linked_from_seed_pages} of {t.known} known domains (seed domains left out, as in recall)"
        " are linked from a seed page.\n"
        for vertical, t in sorted(targets.items())
        if t.linked_from_seed_pages is not None
    ]
    return "".join(lines)


def _tuning_note(runs: list[Run]) -> str:
    tuned = sorted({run.vertical for run in runs if run.meta.get("tuning_set")})
    if not tuned:
        return ""
    names = ", ".join(tuned)
    return (
        f"I tuned the priority weights on {names} only, so {names} is the tuning set; "
        "the other verticals played no part in choosing them.\n"
    )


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


def _markdown(
    runs: list[Run],
    discovery_cells: list[list[str]],
    chaos_rows: list[dict],
    targets: dict[str, KnownTargets],
    tuning_note: str | None = None,
) -> str:
    parts = [
        "# Benchmark results\n",
        _tuning_note(runs),
        f"{tuning_note}\n" if tuning_note else "",
        "## Discovery\n",
        _table(DISCOVERY_HEADER, discovery_cells) if discovery_cells else "No runs yet.\n",
        _seed_link_lines(targets),
        "## Chaos\n",
        _table(CHAOS_HEADER, [_chaos_cells(row) for row in chaos_rows]) if chaos_rows else "No chaos run yet.\n",
        "## Run settings\n",
        _table(SETTINGS_HEADER, [_settings_cells(run) for run in runs]) if runs else "No runs yet.\n",
        _settings_warnings(runs),
        "![Relevant domains found against pages fetched](curves.png)\n",
        NOTES,
    ]
    return "\n".join(part for part in parts if part)


README_START = "<!-- results:start -->"
README_END = "<!-- results:end -->"
README_PATH = REPO_DIR / "README.md"


def embed_in_readme(path: Path, section: str) -> None:
    """Replace what sits between the results markers in path with section."""
    text = path.read_text()
    start, end = text.find(README_START), text.find(README_END)
    if start < 0 or end < start:
        raise ValueError(f"{path} needs {README_START} and then {README_END} on their own lines")
    head, tail = text[: start + len(README_START)], text[end:]
    path.write_text(f"{head}\n{section}{tail}")


def _readme_section(
    runs: list[Run],
    discovery_cells: list[list[str]],
    chaos_rows: list[dict],
    targets: dict[str, KnownTargets],
    curves: dict[str, dict[str, list[list[int]]]],
    tuning_note: str | None,
    out_dir: Path,
    readme_dir: Path,
) -> str:
    """The discovery and chaos tables for the README, with links into out_dir."""

    def link(name: str) -> str:
        return Path(os.path.relpath(out_dir / name, readme_dir)).as_posix()

    archive = out_dir / "archive" / "README.md"
    earlier = (
        f" My first runs showed a flaw in the priority order; they and the fix are described in"
        f" [{link('archive/README.md')}]({link('archive/README.md')})."
        if archive.is_file() else ""
    )
    parts = [
        f"These tables are written by `python -m bench.report` from the raw rows of each run; I do not edit"
        f" them. Run settings and how every column is defined are in [{link('RESULTS.md')}]({link('RESULTS.md')})."
        f"{earlier}\n",
        _tuning_note(runs),
        f"{tuning_note}\n" if tuning_note else "",
        "### Discovery\n",
        _table(DISCOVERY_HEADER, discovery_cells) if discovery_cells else "No runs yet.\n",
        _seed_link_lines(targets),
        _exhausted_lines(runs, curves),
        _settings_warnings(runs),
        f"![Relevant domains found against pages fetched]({link('curves.png')})\n" if runs else "",
        "### Chaos\n",
        _table(CHAOS_HEADER, [_chaos_cells(row) for row in chaos_rows]) if chaos_rows else "No chaos run yet.\n",
        f"Chaos columns: {CHAOS_DEFINITION}\n" if chaos_rows else "",
    ]
    return "\n".join(part for part in parts if part)


def _exhausted_lines(runs: list[Run], curves: dict[str, dict[str, list[list[int]]]]) -> str:
    """For verticals where both orders ran out of links, say the totals cannot differ much and compare earlier."""
    lines = []
    for vertical in sorted({run.vertical for run in runs}):
        pair = {run.mode: run for run in runs if run.vertical == vertical and run.mode in COMPARED_MODES}
        if set(pair) != set(COMPARED_MODES) or any(run.job.get("stop_reason") != "frontier_empty" for run in pair.values()):
            continue
        totals = {mode: (run.job["pages_fetched"] or 0, len(discovered_relevant(run))) for mode, run in pair.items()}
        checkpoint = min(pages for pages, _ in totals.values()) // 2
        early = {mode: relevant_by(curves[vertical][mode], checkpoint) for mode in COMPARED_MODES}
        lines.append(
            f"- {vertical}: both orders ran out of links to follow before the page budget, so both end near the"
            f" same total (priority {totals['priority'][1]:,} relevant in {totals['priority'][0]:,} pages,"
            f" fifo {totals['fifo'][1]:,} in {totals['fifo'][0]:,}). Only how early they are found differs:"
            f" by page {checkpoint:,}, priority had {early['priority']:,} and fifo {early['fifo']:,}.\n"
        )
    return "".join(lines)


def relevant_by(points: list[list[int]], pages: int) -> int:
    """Relevant domains found by the given page count, from the last curve point at or before it."""
    return max((relevant for fetched, relevant in points if fetched <= pages), default=0)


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
    parser.add_argument("--results-dir", type=Path, default=RESULTS_DIR, help="folder of dated run folders")
    parser.add_argument("--out-dir", type=Path, default=BENCH_DIR, help="where RESULTS.md, results.json and curves.png go")
    parser.add_argument("--precision-dir", type=Path, default=PRECISION_DIR,
                        help="folder of hand-checked precision samples (precision_<vertical>.csv)")
    parser.add_argument("--readme", type=Path, help="README to put the tables in; by default README.md,"
                        " but only when --results-dir and --out-dir are left at their defaults")
    args = parser.parse_args(argv)
    readme = args.readme
    if readme is None and (args.results_dir, args.out_dir) == (RESULTS_DIR, BENCH_DIR):
        readme = README_PATH
    write_report(results_dir=args.results_dir, precision_dir=args.precision_dir, out_dir=args.out_dir, readme=readme)


if __name__ == "__main__":
    main()
