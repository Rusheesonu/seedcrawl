import json

import pytest

from bench.report import write_report
from tests.bench_helpers import domain, job_row, write_run

START = "2026-12-14T10:00:00+00:00"
CRAWLED = [
    domain("seed.com", "relevant", 0, "seed"),
    domain("a.com", "relevant", 1, "roaster", "https://seed.com/"),
    domain("b.com", "relevant", 2, "roaster", "https://a.com/"),
    domain("c.com", "irrelevant", 1, "grinder maker"),
    domain("d.com", "unreadable", 1, "too short"),
    domain("e.com", "relevant", 1, "roaster"),
]


def judged(name: str) -> dict:
    return {"type": "domain_judged", "payload": {"domain": name, "status": "relevant"}}


def fetch(url: str, token: str | None, committed: bool) -> dict:
    return {"url": url, "lease_token": token, "committed": committed}


def row(url: str, state: str, attempts: int, token: str | None = None) -> dict:
    return {"url": url, "state": state, "attempts": attempts, "lease_token": token}


@pytest.fixture
def bench(tmp_path):
    results, verticals, precision = tmp_path / "results", tmp_path / "verticals", tmp_path / "precision"
    verticals.mkdir()
    precision.mkdir()
    (verticals / "coffee.yaml").write_text("known:\n  - a.com\n  - c.com\n  - seed.com\n  - z.com\n")
    (verticals / "devtools.yaml").write_text("known:\n  - x.dev\n")
    (precision / "precision_coffee.csv").write_text(
        "domain,reason,found_from,url,correct\n"
        "a.com,roaster,,https://a.com/,y\n"
        "b.com,roaster,,https://b.com/,n\n"
        "e.com,roaster,,https://e.com/,unreadable\n"
        "f.com,roaster,,https://f.com/,\n"
        "g.com,roaster,,https://g.com/,Yes\n"
    )

    write_run(results, "2026-12-13", "coffee-priority",
              job=job_row(9, "9", START, "2026-12-14T11:00:00+00:00", "budget_usd"), domains=[])
    write_run(
        results, "2026-12-14", "coffee-priority",
        job=job_row(400, "0.5000", START, "2026-12-14T10:12:34+00:00", "budget_pages"),
        domains=CRAWLED,
        curve=[{"pages": 50, "relevant": 1}, {"pages": 100, "relevant": 2}],
        meta={"workers": 2, "concurrency": 8, "git_commit": "abc123", "model": "claude-haiku-5-5"},
    )
    write_run(
        results, "2026-12-14", "coffee-fifo",
        job=job_row(400, "0.4", START, "2026-12-14T10:05:00+00:00", "budget_pages"),
        domains=CRAWLED[:2] + [domain("c.com", "irrelevant", 1)],
        curve=[{"pages": 50, "relevant": 0}],
    )
    write_run(
        results, "2026-12-14", "devtools-priority",
        job=job_row(100, "0.1", START, "2026-12-14T10:00:59+00:00", "budget_usd", settled=False),
        domains=[domain("gh.com", "relevant", 0, "seed"), domain("y.dev", "irrelevant", 1)],
    )
    write_run(
        results, "2026-12-14", "coffee-chaos",
        job=job_row(200, "0.2", START, "2026-12-14T10:10:00+00:00", "budget_pages"),
        domains=CRAWLED[:2],
        meta={"kills": 4},
        frontier=[
            row("https://u1.com/", "done", 2, "T1"),
            row("https://u2.com/", "failed", 3),
            row("https://u3.com/", "queued", 1),
            row("https://u4.com/", "cancelled", 1),
            row("https://u5.com/", "cancelled", 0),
            row("https://u6.com/", "queued", 0),
            row("https://h.com/", "done", 1, "T7"),
            row("https://u8.com/", "done", 2, "T8b"),
        ],
        fetch_log=[
            fetch("https://u1.com/", "T0", False),
            fetch("https://u1.com/", "T1", True),
            fetch("https://u2.com/", "X", False),
            fetch("https://h.com/", "T7", True),
            fetch("https://h.com/about", "T7", True),
            fetch("https://h.com/about", "T9", True),
            fetch("https://u8.com/", "T8a", True),
            fetch("https://u8.com/", "T8b", True),
        ],
        events=[judged("h.com"), judged("h.com"), judged("k.com"), {"type": "curve", "payload": {}}],
    )
    out = tmp_path / "out"
    write_report(results, verticals, precision, out)
    return out


def table_row(markdown: str, section: str, *first_cells: str) -> list[str]:
    body = markdown.split(f"## {section}\n", 1)[1].split("\n## ", 1)[0]
    prefix = "| " + " | ".join(first_cells) + " |"
    lines = [line for line in body.splitlines() if line.startswith(prefix)]
    assert len(lines) == 1, f"expected one row starting {prefix!r}, got {lines}"
    return [cell.strip() for cell in lines[0].strip("|").split("|")]


def test_discovery_rows_use_the_latest_run_and_exact_cells(bench):
    markdown = (bench / "RESULTS.md").read_text()

    assert table_row(markdown, "Discovery", "coffee", "priority") == [
        "coffee", "priority", "2026-12-14", "400", "3", "7.5", "67% (n=3)", "1/3 (33%)",
        "$0.1667", "133.3", "12m 34s", "budget_pages",
    ]
    assert table_row(markdown, "Discovery", "coffee", "fifo") == [
        "coffee", "fifo", "2026-12-14", "400", "1", "2.5", "not sampled", "1/3 (33%)",
        "$0.4000", "400.0", "5m 00s", "budget_pages",
    ]


def test_unchecked_precision_and_unsettled_job_are_said_plainly(bench):
    markdown = (bench / "RESULTS.md").read_text()

    assert table_row(markdown, "Discovery", "devtools", "priority") == [
        "devtools", "priority", "2026-12-14", "100", "0", "0.0", "not checked yet", "0/1 (0%)",
        "n/a", "n/a", "0m 59s", "budget_usd (not settled)",
    ]


def test_chaos_row(bench):
    markdown = (bench / "RESULTS.md").read_text()

    assert table_row(markdown, "Chaos", "coffee") == [
        "coffee", "4", "2 (failed 1, queued 1)", "1", "1", "1", "3",
    ]


def test_report_states_how_it_was_made(bench):
    markdown = (bench / "RESULTS.md").read_text()

    assert "Priority weights were tuned on coffee only" in markdown
    assert "robots.txt" in markdown
    assert chr(0x2014) not in markdown, "no em dashes in published copy"


def test_results_json_carries_the_same_numbers(bench):
    data = json.loads((bench / "results.json").read_text())

    coffee = next(r for r in data["runs"] if (r["vertical"], r["mode"]) == ("coffee", "priority"))
    assert coffee["pages"] == 400
    assert coffee["relevant"] == 3
    assert coffee["precision"] == {"correct": 2, "checked": 3}
    assert coffee["recall"] == {"found": 1, "known": 3}
    assert coffee["usd"] == "0.5000"
    assert coffee["wall_seconds"] == 754
    devtools = next(r for r in data["runs"] if r["vertical"] == "devtools")
    assert devtools["precision"] is None
    assert data["chaos"] == [{
        "vertical": "coffee", "date": "2026-12-14", "kills": 4, "lost_urls": 2,
        "lost_by_state": {"failed": 1, "queued": 1}, "cancelled_by_stop": 1,
        "duplicate_committed_fetches": 1, "duplicate_verdicts": 1, "repeat_requests": 3,
    }]
    assert data["curves"]["coffee"]["priority"] == [[0, 0], [50, 1], [100, 2], [400, 3]]


def test_curves_png_is_written(bench):
    assert (bench / "curves.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_unclear_precision_value_is_an_error(tmp_path):
    from bench.metrics import precision

    sample = tmp_path / "precision_coffee.csv"
    sample.write_text("domain,reason,found_from,url,correct\na.com,,,,maybe\n")

    with pytest.raises(ValueError, match="maybe"):
        precision(sample)
