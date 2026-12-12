import csv

import pytest

from bench.sample import write_sample
from tests.bench_helpers import domain, job_row, write_run

START = "2026-12-14T10:00:00+00:00"


def priority_run(results, count: int) -> None:
    domains = [domain("seed.com", "relevant", 0, "seed")]
    domains += [domain(f"r{i:03d}.com", "relevant", 1 + i % 3, f"reason {i}", "https://seed.com/") for i in range(count)]
    domains += [domain("no.com", "irrelevant", 1), domain("gone.com", "unreadable", 1)]
    frontier = [{"url": "https://www.r000.com/", "domain": "r000.com", "kind": "home"}]
    write_run(results, "2026-12-14", "coffee-priority", job=job_row(1, "0", START, START, "done"),
              domains=domains, frontier=frontier)


def read(path):
    with path.open(newline="") as rows:
        return list(csv.DictReader(rows))


def test_sample_is_deterministic_and_holds_only_discovered_relevant_domains(tmp_path):
    priority_run(tmp_path / "results", 150)
    first = write_sample("coffee", tmp_path / "results", tmp_path / "a")
    second = write_sample("coffee", tmp_path / "results", tmp_path / "b")

    rows = read(first)
    assert first.name == "precision_coffee.csv"
    assert first.read_text() == second.read_text()
    assert len(rows) == 100
    assert len({r["domain"] for r in rows}) == 100
    assert all(r["domain"].startswith("r") for r in rows)
    assert list(rows[0]) == ["domain", "reason", "found_from", "url", "correct"]
    assert all(r["correct"] == "" for r in rows)


def test_small_runs_are_sampled_whole_with_their_home_urls(tmp_path):
    priority_run(tmp_path / "results", 3)

    rows = read(write_sample("coffee", tmp_path / "results", tmp_path / "out"))

    assert [r["domain"] for r in rows] == ["r000.com", "r001.com", "r002.com"]
    assert rows[0]["url"] == "https://www.r000.com/"
    assert rows[1]["url"] == "https://r001.com/"
    assert rows[1]["reason"] == "reason 1"
    assert rows[1]["found_from"] == "https://seed.com/"


def test_an_existing_sample_is_never_overwritten(tmp_path):
    priority_run(tmp_path / "results", 3)
    path = write_sample("coffee", tmp_path / "results", tmp_path / "out")
    path.write_text(path.read_text().replace("https://r001.com/,", "https://r001.com/,y"))

    with pytest.raises(FileExistsError):
        write_sample("coffee", tmp_path / "results", tmp_path / "out")
    assert ",y" in path.read_text()
