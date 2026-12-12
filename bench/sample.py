"""Draw the precision sample for one vertical.

    python -m bench.sample --vertical coffee

Writes bench/precision/precision_<vertical>.csv: up to 100 domains, drawn at
random (seed 42) from the discovered relevant domains of the vertical's latest
priority run, each tagged with that run's job id. Each is checked by hand on
the live site and its `correct` cell filled with y or n (or `unreadable` if
the site could not be read). An existing file is never overwritten, so
hand-filled answers are safe.
"""

import argparse
import csv
import random
from pathlib import Path

from bench.runs import PRECISION_DIR, RESULTS_DIR, discovered_relevant, latest_runs, load_run

SAMPLE_SIZE = 100
SAMPLE_SEED = 42
COLUMNS = ["domain", "found_from", "url", "job_id", "correct"]


def write_sample(vertical: str, results_dir: Path = RESULTS_DIR, out_dir: Path = PRECISION_DIR) -> Path:
    path = out_dir / f"precision_{vertical}.csv"
    if path.exists():
        raise FileExistsError(f"{path} already exists; move it away to draw a new sample")
    run_dir = latest_runs(results_dir).get((vertical, "priority"))
    if run_dir is None:
        raise FileNotFoundError(f"no priority run for {vertical} under {results_dir}")
    run = load_run(run_dir)
    relevant = sorted(discovered_relevant(run), key=lambda d: d["domain"])
    picked = random.Random(SAMPLE_SEED).sample(relevant, min(SAMPLE_SIZE, len(relevant)))
    homes = {row["domain"]: row["url"] for row in run.frontier if row["kind"] == "home"}
    out_dir.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=COLUMNS)
        writer.writeheader()
        for d in sorted(picked, key=lambda d: d["domain"]):
            writer.writerow({
                "domain": d["domain"],
                "found_from": d.get("found_from") or "",
                "url": homes.get(d["domain"], f"https://{d['domain']}/"),
                "job_id": run.job["id"],
                "correct": "",
            })
    return path


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.sample", description=__doc__.splitlines()[0])
    parser.add_argument("--vertical", required=True)
    args = parser.parse_args(argv)
    print(write_sample(args.vertical))


if __name__ == "__main__":
    main()
