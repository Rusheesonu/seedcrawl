"""Benchmark metrics, computed from one run's raw rows.

Discovered domains are those with hops >= 1; seed domains never count. Page
and spend totals come from the job row as it stood once the job settled, so
work that was still in flight when the job stopped is included.
"""

import csv
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from bench.runs import Run, discovered_relevant

CORRECT = {"y", "yes", "1", "true"}
WRONG = {"n", "no", "0", "false"}
# A site that could not be read when checked by hand; left out, like the
# crawler's own unreadable verdicts.
UNREADABLE = {"unreadable"}


@dataclass(frozen=True)
class Precision:
    correct: int
    checked: int


@dataclass(frozen=True)
class Recall:
    found: int
    known: int


@dataclass(frozen=True)
class Quality:
    pages: int
    relevant: int
    usd: Decimal
    wall_seconds: float | None
    stop_reason: str | None
    settled: bool
    recall: Recall

    @property
    def relevant_per_1000_pages(self) -> float | None:
        return self.relevant / self.pages * 1000 if self.pages else None

    @property
    def usd_per_relevant(self) -> Decimal | None:
        return self.usd / self.relevant if self.relevant else None

    @property
    def pages_per_relevant(self) -> float | None:
        return self.pages / self.relevant if self.relevant else None


@dataclass(frozen=True)
class Chaos:
    kills: int | None
    lost_urls: int
    lost_by_state: dict[str, int]
    cancelled_by_stop: int
    duplicate_committed_fetches: int
    duplicate_verdicts: int
    repeat_requests: int


def quality(run: Run, known: list[str]) -> Quality:
    job = run.job
    return Quality(
        pages=job["pages_fetched"] or 0,
        relevant=len(discovered_relevant(run)),
        usd=Decimal(str(job["usd_spent"] or 0)),
        wall_seconds=_seconds_between(job.get("started_at"), job.get("finished_at")),
        stop_reason=job.get("stop_reason"),
        settled=job.get("settled_at") is not None,
        recall=recall(run, known),
    )


def recall(run: Run, known: list[str]) -> Recall:
    """Share of the known list the crawl found and judged relevant.

    Known domains that are also seed domains of this job are left out: a
    seed is not a discovery.
    """
    seeds = {d["domain"] for d in run.domains if d["hops"] == 0}
    targets = set(known) - seeds
    found = targets & {d["domain"] for d in discovered_relevant(run)}
    return Recall(found=len(found), known=len(targets))


def precision(csv_path: Path) -> Precision | None:
    """Hand-checked precision from a filled sample, or None if nothing is checked yet.

    Blank `correct` cells are unchecked and unreadable sites are excluded;
    any other value that is not a clear yes or no is an error, not a guess.
    """
    if not csv_path.is_file():
        return None
    correct = checked = 0
    with csv_path.open(newline="") as rows:
        for row in csv.DictReader(rows):
            value = (row.get("correct") or "").strip().lower()
            if not value or value in UNREADABLE:
                continue
            if value not in CORRECT | WRONG:
                raise ValueError(f"{csv_path}: unclear correct value {value!r} for {row['domain']}")
            checked += 1
            correct += value in CORRECT
    return Precision(correct, checked) if checked else None


def chaos(run: Run) -> Chaos:
    lost = Counter(
        row["state"] for row in run.frontier
        if row["attempts"] >= 1 and row["state"] not in ("done", "cancelled")
    )
    return Chaos(
        kills=run.meta.get("kills"),
        lost_urls=sum(lost.values()),
        lost_by_state=dict(sorted(lost.items())),
        cancelled_by_stop=sum(
            1 for row in run.frontier if row["attempts"] >= 1 and row["state"] == "cancelled"
        ),
        duplicate_committed_fetches=duplicate_committed_fetches(run),
        duplicate_verdicts=duplicate_verdicts(run),
        repeat_requests=repeat_requests(run),
    )


def duplicate_committed_fetches(run: Run) -> int:
    """URLs whose fetch was committed by more than one lease.

    A home lease may also fetch a second page of the domain (its /about, say)
    under the home row's token. Such a fetch is the home row's result, not
    the second URL's, so it is not counted against that URL. A committed
    token that no frontier row holds any more is counted: it can only come
    from a lease whose result was written twice.
    """
    owner = {row["lease_token"]: row["url"] for row in run.frontier if row["lease_token"]}
    leases_per_url: dict[str, set[str]] = defaultdict(set)
    for fetch in run.fetch_log:
        if not fetch["committed"]:
            continue
        lease_url = owner.get(fetch["lease_token"])
        if lease_url is None or lease_url == fetch["url"]:
            leases_per_url[fetch["url"]].add(fetch["lease_token"])
    return sum(1 for tokens in leases_per_url.values() if len(tokens) > 1)


def duplicate_verdicts(run: Run) -> int:
    """Domains with more than one domain_judged event."""
    judged = Counter(e["payload"]["domain"] for e in run.events if e["type"] == "domain_judged")
    return sum(1 for count in judged.values() if count > 1)


def repeat_requests(run: Run) -> int:
    """Page requests beyond the first for each URL, committed or not."""
    return sum(count - 1 for count in Counter(f["url"] for f in run.fetch_log).values())


def _seconds_between(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
