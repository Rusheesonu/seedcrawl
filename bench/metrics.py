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
from seedcrawl.frontier import MAX_REAP_ATTEMPTS
from seedcrawl.urls import registrable_domain

CORRECT = {"y", "yes", "1", "true"}
WRONG = {"n", "no", "0", "false"}
# A site that could not be read when checked by hand; left out, like the
# crawler's own unreadable verdicts.
UNREADABLE = {"unreadable"}


class OtherRunSample(ValueError):
    """The precision sample was drawn from a different job than the one reported."""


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
    relevant_hop_1: int
    relevant_hop_2_plus: int
    usd: Decimal
    wall_seconds: float | None
    stop_reason: str | None
    settled: bool
    recall: Recall
    recall_beyond_seed_pages: Recall | None
    repeat_requests: int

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
    judged_errors: int
    failed_after_repeated_kills: int
    cancelled_after_stop: int
    duplicate_committed_fetches: int
    duplicate_verdicts: int
    repeat_requests: int


@dataclass(frozen=True)
class KnownTargets:
    """A vertical's known list, as recall denominators shared by all its runs.

    `all_known` leaves out the vertical's seed domains: a seed is not a
    discovery. `known` and `linked_from_seed_pages` count within it, so they
    share the recall denominator. `beyond_seed_pages` also leaves out every known domain a seed
    page links to (bench/verticals/<vertical>.seed_links.json), or is None
    when those links were not recorded.
    """

    known: int
    linked_from_seed_pages: int | None
    all_known: frozenset[str]
    beyond_seed_pages: frozenset[str] | None


def known_targets(vertical: dict, seed_links: dict | None) -> KnownTargets:
    known = set(vertical.get("known") or [])
    seeds = vertical.get("seeds") or []
    all_known = frozenset(known - {registrable_domain(url) for url in seeds})
    if seed_links is None:
        return KnownTargets(len(all_known), None, all_known, None)
    recorded = [page["url"] for page in seed_links["pages"]]
    if recorded != seeds:
        raise ValueError("seed links were recorded for other seeds; run bench/seed_links.py again")
    linked = {domain for page in seed_links["pages"] for domain in page["domains"]}
    return KnownTargets(len(all_known), len(all_known & linked), all_known, all_known - linked)


def quality(run: Run, targets: KnownTargets) -> Quality:
    job = run.job
    relevant = discovered_relevant(run)
    return Quality(
        pages=job["pages_fetched"] or 0,
        relevant=len(relevant),
        relevant_hop_1=sum(1 for d in relevant if d["hops"] == 1),
        relevant_hop_2_plus=sum(1 for d in relevant if d["hops"] >= 2),
        usd=Decimal(str(job["usd_spent"] or 0)),
        wall_seconds=_seconds_between(job.get("started_at"), job.get("finished_at")),
        stop_reason=job.get("stop_reason"),
        settled=job.get("settled_at") is not None,
        recall=recall(run, targets.all_known),
        recall_beyond_seed_pages=(
            None if targets.beyond_seed_pages is None else recall(run, targets.beyond_seed_pages)
        ),
        repeat_requests=repeat_requests(run),
    )


def recall(run: Run, targets: frozenset[str]) -> Recall:
    """How many of the target domains the crawl found and judged relevant."""
    found = targets & {d["domain"] for d in discovered_relevant(run)}
    return Recall(found=len(found), known=len(targets))


def precision(csv_path: Path, job_id: str) -> Precision | None:
    """Hand-checked precision from a filled sample, or None if nothing is checked yet.

    Blank `correct` cells are unchecked and unreadable sites are excluded;
    any other value that is not a clear yes or no is an error, not a guess.
    Raises OtherRunSample if the sample was drawn from another job.
    """
    if not csv_path.is_file():
        return None
    correct = checked = 0
    with csv_path.open(newline="") as rows:
        for row in csv.DictReader(rows):
            if row.get("job_id") != job_id:
                raise OtherRunSample(f"{csv_path} was drawn from job {row.get('job_id')!r}, not {job_id!r}")
            value = (row.get("correct") or "").strip().lower()
            if not value or value in UNREADABLE:
                continue
            if value not in CORRECT | WRONG:
                raise ValueError(f"{csv_path}: unclear correct value {value!r} for {row['domain']}")
            checked += 1
            correct += value in CORRECT
    return Precision(correct, checked) if checked else None


def chaos(run: Run) -> Chaos:
    """Sort every frontier row that was leased but did not end done.

    Rows cancelled once the job had stopped, rows that failed after being
    reaped MAX_REAP_ATTEMPTS times, and homepage rows whose domain was given
    an error verdict are each counted on their own. Every other such row,
    including rows left queued in a stopped job, is lost.
    """
    status = {d["domain"]: d["status"] for d in run.domains}
    counts: Counter = Counter()
    lost: Counter = Counter()
    for row in run.frontier:
        if row["attempts"] < 1 or row["state"] == "done":
            continue
        if row["state"] == "cancelled":
            counts["cancelled"] += 1
        elif row["state"] == "failed" and row["attempts"] >= MAX_REAP_ATTEMPTS:
            counts["killed"] += 1
        elif row["state"] == "failed" and row["kind"] == "home" and status.get(row["domain"]) == "error":
            counts["judged"] += 1
        else:
            lost[row["state"]] += 1
    return Chaos(
        kills=run.meta.get("kills"),
        lost_urls=sum(lost.values()),
        lost_by_state=dict(sorted(lost.items())),
        judged_errors=counts["judged"],
        failed_after_repeated_kills=counts["killed"],
        cancelled_after_stop=counts["cancelled"],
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
