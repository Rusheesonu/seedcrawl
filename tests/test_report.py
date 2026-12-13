import json

import pytest

from bench.metrics import precision
from bench.report import main, write_report
from bench.runs import latest_runs
from tests.bench_helpers import domain, job_row, write_run

START = "2026-12-14T10:00:00+00:00"
SEED = "https://seed.com/"
TUNED = {"tuning_set": True}
CRAWLED = [
    domain("seed.com", "relevant", 0),
    domain("a.com", "relevant", 1, SEED),
    domain("b.com", "relevant", 2, "https://a.com/"),
    domain("c.com", "irrelevant", 1, SEED),
    domain("d.com", "unreadable", 1, SEED),
    domain("e.com", "relevant", 1, "https://seed.com/more"),
]
SAMPLE_HEADER = "domain,found_from,url,job_id,correct\n"


def judged(name: str) -> dict:
    return {"type": "domain_judged", "payload": {"domain": name, "status": "relevant"}}


def fetch(url: str, token: str | None = None, committed: bool = False) -> dict:
    return {"url": url, "lease_token": token, "committed": committed}


def row(url: str, state: str, attempts: int, token: str | None = None, kind: str = "expand") -> dict:
    domain_name = url.split("/")[2]
    return {"url": url, "domain": domain_name, "kind": kind, "state": state, "attempts": attempts,
            "lease_token": token}


def write_bench(tmp_path):
    results, verticals, precision_dir = tmp_path / "results", tmp_path / "verticals", tmp_path / "precision"
    verticals.mkdir()
    precision_dir.mkdir()
    known = ["a.com", "b.com", "c.com", "seed.com", "y.com", "z.com"]
    (verticals / "coffee.yaml").write_text(
        f"seeds:\n  - {SEED}\nknown:\n" + "".join(f"  - {d}\n" for d in known)
    )
    (verticals / "coffee.seed_links.json").write_text(json.dumps(
        {"pages": [{"url": SEED, "status": 200, "domains": ["a.com", "c.com", "other.com", "seed.com"]}]}
    ))
    (verticals / "devtools.yaml").write_text("known:\n  - x.dev\n")
    (precision_dir / "precision_coffee.csv").write_text(
        SAMPLE_HEADER
        + "a.com,,https://a.com/,job-cp,y\n"
        + "b.com,,https://b.com/,job-cp,n\n"
        + "e.com,,https://e.com/,job-cp,unreadable\n"
        + "f.com,,https://f.com/,job-cp,\n"
        + "g.com,,https://g.com/,job-cp,Yes\n"
    )
    (precision_dir / "precision_devtools.csv").write_text(SAMPLE_HEADER + "y.dev,,https://y.dev/,old-job,y\n")
    (precision_dir / "precision_venues.csv").write_text(SAMPLE_HEADER + "v.com,,https://v.com/,job-vp,\n")

    write_run(results, "2026-12-13", "coffee-priority",
              job=job_row(9, "9", START, "2026-12-14T11:00:00+00:00", "budget_usd"), domains=[])
    write_run(
        results, "2026-12-14", "coffee-priority",
        job=job_row(400, "0.5000", START, "2026-12-14T10:12:34+00:00", "budget_pages", job_id="job-cp", seeds=[SEED]),
        domains=CRAWLED,
        curve=[{"pages": 50, "relevant": 1}, {"pages": 100, "relevant": 2}],
        fetch_log=[fetch("https://a.com/"), fetch("https://a.com/"), fetch(SEED)],
        meta={**TUNED, "workers": 2, "concurrency": 8, "git_commit": "abc123", "git_dirty": False,
              "model": "claude-haiku-5-5", "budget": {"pages": 2000, "usd": "2", "minutes": 30}},
    )
    write_run(
        results, "2026-12-14", "coffee-fifo",
        job=job_row(400, "0.4", START, "2026-12-14T10:05:00+00:00", "budget_pages", job_id="job-cf", seeds=[SEED]),
        domains=CRAWLED[:2] + [domain("c.com", "irrelevant", 1, SEED)],
        curve=[{"pages": 50, "relevant": 0}],
        meta=TUNED,
    )
    write_run(
        results, "2026-12-14", "devtools-priority",
        job=job_row(100, "0.1", START, "2026-12-14T10:00:59+00:00", "budget_usd", settled=False, job_id="job-dp"),
        domains=[domain("gh.com", "relevant", 0), domain("y.dev", "irrelevant", 1)],
    )
    write_run(
        results, "2026-12-14", "venues-priority",
        job=job_row(10, "0.01", START, "2026-12-14T10:01:00+00:00", "frontier_empty", job_id="job-vp"),
        domains=[domain("v.com", "relevant", 1)],
    )
    write_run(
        results, "2026-12-14", "coffee-chaos",
        job=job_row(200, "0.2", START, "2026-12-14T10:10:00+00:00", "budget_pages", job_id="job-cc", seeds=[SEED]),
        domains=CRAWLED[:2] + [domain("j.com", "error", 1, SEED), domain("m.com", "error", 1, SEED)],
        meta={**TUNED, "kills": 4, "chaos_interval_seconds": 20.0},
        frontier=[
            row("https://u1.com/", "done", 2, "T1"),
            row("https://u2.com/", "failed", 3),
            row("https://u3.com/", "queued", 1),
            row("https://u4.com/", "cancelled", 1),
            row("https://u5.com/", "cancelled", 0),
            row("https://u6.com/", "queued", 0),
            row("https://h.com/", "done", 1, "T7", kind="home"),
            row("https://u8.com/", "done", 2, "T8b"),
            row("https://j.com/", "failed", 3, kind="home"),
            row("https://m.com/", "failed", 10, kind="home"),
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
    write_report(results, verticals, precision_dir, out)
    return out


@pytest.fixture
def bench(tmp_path):
    return write_bench(tmp_path)


def table_row(markdown: str, section: str, *first_cells: str) -> list[str]:
    body = markdown.split(f"## {section}\n", 1)[1].split("\n## ", 1)[0]
    prefix = "| " + " | ".join(first_cells) + " |"
    lines = [line for line in body.splitlines() if line.startswith(prefix)]
    assert len(lines) == 1, f"expected one row starting {prefix!r}, got {lines}"
    return [cell.strip() for cell in lines[0].strip("|").split("|")]


def test_discovery_rows_use_the_latest_run_and_exact_cells(bench):
    markdown = (bench / "RESULTS.md").read_text()

    assert table_row(markdown, "Discovery", "coffee (tuning set)", "priority") == [
        "coffee (tuning set)", "priority", "2026-12-14", "400", "3", "2", "1", "7.5", "67% (n=3)",
        "2/5 (40%)", "1/3 (33%)", "$0.1667", "133.3", "1", "12m 34s", "budget_pages",
    ]
    assert table_row(markdown, "Discovery", "coffee (tuning set)", "fifo") == [
        "coffee (tuning set)", "fifo", "2026-12-14", "400", "1", "1", "0", "2.5", "not sampled",
        "1/5 (20%)", "0/3 (0%)", "$0.4000", "400.0", "0", "5m 00s", "budget_pages",
    ]


def test_unchecked_foreign_and_unsettled_cases_are_said_plainly(bench):
    markdown = (bench / "RESULTS.md").read_text()

    assert table_row(markdown, "Discovery", "devtools", "priority") == [
        "devtools", "priority", "2026-12-14", "100", "0", "0", "0", "0.0", "sample from another run",
        "0/1 (0%)", "seed links not recorded", "n/a", "n/a", "0", "0m 59s", "budget_usd (not settled)",
    ]
    assert table_row(markdown, "Discovery", "venues", "priority")[8:11] == [
        "not checked yet", "no known domains", "seed links not recorded",
    ]


def test_chaos_row_puts_each_unfinished_row_in_one_column(bench):
    markdown = (bench / "RESULTS.md").read_text()

    assert table_row(markdown, "Chaos", "coffee") == [
        "coffee", "4", "2 (failed 1, queued 1)", "1", "1", "1", "1", "1", "3",
    ]


def test_settings_row_shows_commit_and_whether_the_tree_was_clean(bench):
    markdown = (bench / "RESULTS.md").read_text()

    assert table_row(markdown, "Run settings", "coffee", "priority") == [
        "coffee", "priority", "abc123", "no", "2,000 / $2 / 30", "n/a", "2", "8", "claude-haiku-5-5",
    ]
    assert table_row(markdown, "Run settings", "coffee", "chaos")[5] == "20s"
    assert table_row(markdown, "Run settings", "devtools", "priority")[2:5] == ["unknown", "unknown", "unknown"]


def test_runs_that_differ_in_code_or_budget_are_flagged(bench):
    markdown = (bench / "RESULTS.md").read_text()

    assert "Warning: the coffee priority and fifo runs differ in git commit and budget" in markdown
    assert "the devtools runs" not in markdown


def test_seed_page_overlap_is_stated_once_per_vertical(bench):
    markdown = (bench / "RESULTS.md").read_text()

    assert "- coffee: 2 of 5 known domains (seed domains left out, as in recall) are linked from a seed page." in markdown
    assert "- devtools:" not in markdown


def test_seed_links_recorded_for_other_seeds_are_refused(tmp_path):
    verticals = tmp_path / "verticals"
    verticals.mkdir()
    (verticals / "coffee.yaml").write_text("seeds:\n  - https://new.com/\nknown:\n  - a.com\n")
    (verticals / "coffee.seed_links.json").write_text(json.dumps({"pages": [{"url": SEED, "domains": []}]}))
    write_run(tmp_path / "results", "2026-12-14", "coffee-fifo",
              job=job_row(1, "0", START, START, "done"), domains=[])

    with pytest.raises(ValueError, match="seed_links.py"):
        write_report(tmp_path / "results", verticals, tmp_path / "precision", tmp_path / "out")


def test_report_states_how_it_was_made(bench):
    markdown = (bench / "RESULTS.md").read_text()

    assert "I tuned the priority weights on coffee only" in markdown
    assert "robots.txt" in markdown
    assert "leaves out the settle tail" in markdown
    assert "Each cell is a single run" in markdown
    assert "recorded in job.json as `terms`" in markdown
    assert chr(0x2014) not in markdown, "no em dashes in published copy"


def test_tuning_note_needs_a_run_that_says_so(tmp_path):
    results = tmp_path / "results"
    write_run(results, "2026-12-14", "devtools-fifo",
              job=job_row(1, "0", START, START, "done"), domains=[])

    write_report(results, tmp_path / "verticals", tmp_path / "precision", tmp_path / "out")

    assert "tuned" not in (tmp_path / "out" / "RESULTS.md").read_text()


def test_results_json_carries_the_same_numbers(bench):
    data = json.loads((bench / "results.json").read_text())

    coffee = next(r for r in data["runs"] if (r["vertical"], r["mode"]) == ("coffee", "priority"))
    assert coffee["tuning_set"] is True
    assert coffee["job_id"] == "job-cp"
    assert (coffee["pages"], coffee["relevant"]) == (400, 3)
    assert (coffee["relevant_hop_1"], coffee["relevant_hop_2_plus"]) == (2, 1)
    assert coffee["precision"] == {"correct": 2, "checked": 3}
    assert coffee["recall"] == {"found": 2, "known": 5}
    assert coffee["recall_beyond_seed_pages"] == {"found": 1, "known": 3}
    assert coffee["usd"] == "0.5000"
    assert coffee["repeat_requests"] == 1
    assert coffee["wall_seconds"] == 754
    devtools = next(r for r in data["runs"] if r["vertical"] == "devtools")
    assert devtools["precision"] is None
    assert devtools["precision_status"] == "sample from another run"
    assert data["chaos"] == [{
        "vertical": "coffee", "date": "2026-12-14", "kills": 4, "lost_urls": 2,
        "lost_by_state": {"failed": 1, "queued": 1}, "judged_errors": 1,
        "failed_after_repeated_kills": 1, "cancelled_after_stop": 1,
        "duplicate_committed_fetches": 1, "duplicate_verdicts": 1, "repeat_requests": 3,
    }]
    assert data["curves"]["coffee"]["priority"] == [[0, 0], [50, 1], [100, 2], [400, 3]]


def test_curves_png_is_written(bench):
    assert (bench / "curves.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_unclear_precision_value_is_an_error(tmp_path):
    sample = tmp_path / "precision_coffee.csv"
    sample.write_text(SAMPLE_HEADER + "a.com,,,job-1,maybe\n")

    with pytest.raises(ValueError, match="maybe"):
        precision(sample, "job-1")


def test_results_json_carries_the_warnings_and_seed_page_overlap(bench):
    data = json.loads((bench / "results.json").read_text())

    assert data["settings_differ"] == {"coffee": ["git commit", "budget"]}
    assert data["targets"]["coffee"] == {"known": 5, "linked_from_seed_pages": 2}
    assert data["targets"]["devtools"] == {"known": 1, "linked_from_seed_pages": None}


def test_a_chaos_run_at_other_settings_does_not_flag_the_comparison(tmp_path):
    results = tmp_path / "results"
    same = {"git_commit": "abc", "budget": {"pages": 100, "usd": "1", "minutes": 10}}
    for mode, meta in (("priority", same), ("fifo", same), ("chaos", {**same, "git_commit": "def"})):
        write_run(results, "2026-12-14", f"coffee-{mode}", job=job_row(1, "0", START, START, "done"),
                  domains=[], meta=meta)

    write_report(results, tmp_path / "verticals", tmp_path / "precision", tmp_path / "out")

    assert json.loads((tmp_path / "out" / "results.json").read_text())["settings_differ"] == {}
    assert "Warning" not in (tmp_path / "out" / "RESULTS.md").read_text()


TUNING_NOTE = (
    "I tuned the rule for extra pages of known domains on a separate vertical (tuning_scisoftware), "
    "never on the verticals reported here; its runs and log are in bench/results/tuning/."
)


def test_tuning_log_adds_the_extra_pages_note(tmp_path):
    results = tmp_path / "results"
    write_run(results, "2026-12-14", "devtools-fifo", job=job_row(1, "0", START, START, "done"), domains=[])
    (results / "tuning").mkdir()
    (results / "tuning" / "README.md").write_text("# Tuning log\n")

    write_report(results, tmp_path / "verticals", tmp_path / "precision", tmp_path / "out")

    assert TUNING_NOTE in (tmp_path / "out" / "RESULTS.md").read_text()
    assert json.loads((tmp_path / "out" / "results.json").read_text())["tuning_note"] == TUNING_NOTE


def test_no_tuning_log_no_extra_pages_note(tmp_path):
    results = tmp_path / "results"
    write_run(results, "2026-12-14", "devtools-fifo", job=job_row(1, "0", START, START, "done"), domains=[])

    write_report(results, tmp_path / "verticals", tmp_path / "precision", tmp_path / "out")

    assert "tuning_scisoftware" not in (tmp_path / "out" / "RESULTS.md").read_text()
    assert json.loads((tmp_path / "out" / "results.json").read_text())["tuning_note"] is None


def test_runs_under_the_tuning_folder_are_never_reported(tmp_path):
    results = tmp_path / "results"
    reported = write_run(results, "2026-12-14", "coffee-fifo", job=job_row(1, "0", START, START, "done"), domains=[])
    # At the scanned depth a tuning run would look like a dated run.
    write_run(results, "tuning", "coffee-fifo", job=job_row(2, "0", START, START, "done"), domains=[])
    write_run(results, "tuning", "tuning_scisoftware-priority", job=job_row(3, "0", START, START, "done"), domains=[])

    assert latest_runs(results) == {("coffee", "fifo"): reported}


README = "# seedcrawl\n\nIntro.\n\n<!-- results:start -->\nstale\n<!-- results:end -->\n\n## After\n"


def test_readme_gets_the_tables_between_the_markers_only(tmp_path):
    readme = tmp_path / "README.md"
    readme.write_text(README)
    (tmp_path / "out" / "archive").mkdir(parents=True)
    (tmp_path / "out" / "archive" / "README.md").write_text("# Earlier runs\n")
    results = tmp_path / "results"
    write_run(results, "2026-12-14", "coffee-chaos",
              job=job_row(5, "0", START, START, "budget_pages"), domains=[], meta={"kills": 2})

    write_report(results, tmp_path / "verticals", tmp_path / "precision", tmp_path / "out", readme=readme)

    text = readme.read_text()
    assert text.startswith("# seedcrawl\n\nIntro.\n\n<!-- results:start -->\n")
    assert text.endswith("<!-- results:end -->\n\n## After\n")
    assert "stale" not in text
    assert table_row(text.replace("### ", "## "), "Chaos", "coffee")[:2] == ["coffee", "2"]
    assert "Chaos columns: every frontier row that was leased at least once" in text
    assert "[out/RESULTS.md](out/RESULTS.md)" in text
    assert "[out/archive/README.md](out/archive/README.md)" in text
    assert "![Relevant domains found against pages fetched](out/curves.png)" in text
    assert chr(0x2014) not in text


def test_readme_section_matches_the_report_and_is_stable(tmp_path):
    readme = tmp_path / "README.md"
    readme.write_text(README)
    out = write_bench(tmp_path)
    results, verticals, precision_dir = tmp_path / "results", tmp_path / "verticals", tmp_path / "precision"

    write_report(results, verticals, precision_dir, out, readme=readme)
    first = readme.read_text()
    write_report(results, verticals, precision_dir, out, readme=readme)

    assert readme.read_text() == first
    report = (out / "RESULTS.md").read_text()
    for cells in (("coffee (tuning set)", "priority"), ("devtools", "priority")):
        assert table_row(first.replace("### ", "## "), "Discovery", *cells) == table_row(report, "Discovery", *cells)
    assert "- coffee: 2 of 5 known domains" in first
    assert "Warning: the coffee priority and fifo runs differ" in first
    assert "I tuned the priority weights on coffee only" in first
    assert "archive/README.md" not in first


def test_readme_without_markers_is_refused(tmp_path):
    readme = tmp_path / "README.md"
    readme.write_text("# seedcrawl\n")

    with pytest.raises(ValueError, match="results:start"):
        write_report(tmp_path / "results", tmp_path / "verticals", tmp_path / "precision", tmp_path / "out",
                     readme=readme)


def test_when_both_orders_empty_the_frontier_the_readme_compares_how_early(tmp_path):
    readme = tmp_path / "README.md"
    readme.write_text(README)
    results = tmp_path / "results"
    for mode, pages, curve, found in (
        ("priority", 210, [{"pages": 50, "relevant": 2}, {"pages": 100, "relevant": 3}], 4),
        ("fifo", 230, [{"pages": 50, "relevant": 1}, {"pages": 100, "relevant": 1}], 5),
    ):
        domains = [domain(f"{mode}{i}.com", "relevant", 1) for i in range(found)]
        write_run(results, "2026-12-14", f"coffee-{mode}", curve=curve, domains=domains,
                  job=job_row(pages, "0", START, START, "frontier_empty"))
    write_run(results, "2026-12-14", "devtools-priority", domains=[],
              job=job_row(9, "0", START, START, "frontier_empty"))

    write_report(results, tmp_path / "verticals", tmp_path / "precision", tmp_path / "out", readme=readme)

    text = readme.read_text()
    assert (
        "- coffee: both orders ran out of links to follow before the page budget, so both end near the same"
        " total (priority 4 relevant in 210 pages, fifo 5 in 230). Only how early they are found differs:"
        " by page 105, priority had 3 and fifo 1.\n"
    ) in text
    assert "- devtools: both orders" not in text


def test_report_cli_leaves_the_readme_alone_for_other_folders(tmp_path, monkeypatch):
    readme = tmp_path / "README.md"
    readme.write_text(README)
    monkeypatch.setattr("bench.report.README_PATH", readme)
    write_run(tmp_path / "results", "2026-12-14", "coffee-fifo",
              job=job_row(1, "0", START, START, "done"), domains=[])

    main(["--results-dir", str(tmp_path / "results"), "--out-dir", str(tmp_path / "out")])

    assert readme.read_text() == README
    assert (tmp_path / "out" / "RESULTS.md").is_file()


def test_a_run_with_no_sample_drawn_is_not_sampled(tmp_path):
    results = tmp_path / "results"
    write_run(results, "2026-12-14", "coffee-priority", job=job_row(1, "0", START, START, "done", job_id="job-x"),
              domains=[])

    main(["--results-dir", str(results), "--out-dir", str(tmp_path / "out"),
          "--precision-dir", str(tmp_path / "no-samples")])

    run = json.loads((tmp_path / "out" / "results.json").read_text())["runs"][0]
    assert run["precision_status"] == "not sampled"
    assert table_row((tmp_path / "out" / "RESULTS.md").read_text(), "Discovery", "coffee", "priority")[8] == "not sampled"
