"""scripts/build_pages.py turns seedcrawl/static into a site for GitHub Pages."""

import base64
import hashlib
import json
import re
import shutil
import subprocess

import pytest

from scripts import build_pages
from seedcrawl.pages import ClientConfig, page_facts


def test_build_copies_the_app_and_writes_the_api_base(tmp_path):
    out = tmp_path / "site"
    build_pages.main(["--api", "https://api.example.org/", "--out", str(out)])
    for name in ("index.html", "app.js", "app.css", "config.js", "vendor/d3-force.min.js"):
        assert (out / name).is_file(), name
    assert (out / "config.js").read_text().splitlines()[:3] == [
        'window.SEEDCRAWL_API = "https://api.example.org";',
        'window.SEEDCRAWL_MODE = "pages";',
        "window.SEEDCRAWL_OPEN = false;",
    ]
    assert (out / ".nojekyll").is_file()


def test_build_puts_a_csp_with_the_api_origin_in_the_page(tmp_path):
    out = tmp_path / "site"
    build_pages.main(["--api", "https://api.example.org/v0", "--out", str(out)])
    html = (out / "index.html").read_text()
    (csp,) = re.findall(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', html)
    assert "connect-src https://api.example.org;" in csp
    assert "script-src 'self';" in csp


def test_build_writes_a_404_page_that_sends_job_paths_to_the_query(tmp_path):
    out = tmp_path / "site"
    build_pages.main(["--api", "https://api.example.org", "--out", str(out)])
    page = (out / "404.html").read_text()
    (script,) = re.findall(r"<script>(.*?)</script>", page, re.S)
    assert "?job=" in script and "/jobs/" in script
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in page


def test_build_writes_open_access_and_example_job(tmp_path):
    out = tmp_path / "site"
    build_pages.main(["--api", "https://api.example.org", "--open",
                      "--example-job", "QiW2eO25mbOS2F9RWzeIVw", "--out", str(out)])
    lines = (out / "config.js").read_text().splitlines()
    assert "window.SEEDCRAWL_OPEN = true;" in lines
    assert 'window.SEEDCRAWL_OPEN_LIMITS = {"pages": 300, "usd": "0.25", "minutes": 10, "running": 2, "per_address": 1, "daily_usd": "2.00"};' in lines
    assert 'window.SEEDCRAWL_EXAMPLE_JOB = "QiW2eO25mbOS2F9RWzeIVw";' in lines


def test_build_refuses_a_bad_example_job(tmp_path):
    with pytest.raises(SystemExit):
        build_pages.main(["--api", "https://api.example.org", "--example-job", "../x", "--out", str(tmp_path / "s")])


def test_build_can_link_the_readme(tmp_path):
    out = tmp_path / "site"
    readme = "https://github.com/someone/seedcrawl/blob/main/README.md"
    build_pages.main(["--api", "https://api.example.org", "--readme", readme, "--out", str(out)])
    assert f'window.SEEDCRAWL_README = "{readme}";' in (out / "config.js").read_text()


def test_build_accepts_a_readme_anchor(tmp_path):
    out = tmp_path / "site"
    readme = "https://github.com/someone/seedcrawl#readme"
    build_pages.main(["--api", "https://api.example.org", "--readme", readme, "--out", str(out)])
    assert f'window.SEEDCRAWL_README = "{readme}";' in (out / "config.js").read_text()


def test_build_refuses_a_readme_that_could_break_out_of_the_string(tmp_path):
    with pytest.raises(SystemExit):
        build_pages.main(["--api", "https://api.example.org", "--readme", 'https://x.org/#"+alert(1)+"', "--out", str(tmp_path / "s")])


def test_build_replaces_an_old_site(tmp_path):
    out = tmp_path / "site"
    out.mkdir()
    (out / ".nojekyll").touch()
    (out / "stale.txt").write_text("old")
    build_pages.main(["--api", "https://api.example.org", "--out", str(out)])
    assert not (out / "stale.txt").exists()


def test_build_leaves_a_directory_it_did_not_make(tmp_path):
    (tmp_path / "notes.txt").write_text("mine")
    with pytest.raises(SystemExit):
        build_pages.main(["--api", "https://api.example.org", "--out", str(tmp_path)])
    assert (tmp_path / "notes.txt").read_text() == "mine"


@pytest.mark.parametrize("api", ["api.example.org", "ftp://api.example.org", "https://x.org/\";alert(1)//"])
def test_build_refuses_a_bad_api_base(tmp_path, api):
    with pytest.raises(SystemExit):
        build_pages.main(["--api", api, "--out", str(tmp_path / "site")])


def redirect_target(path: str) -> str | None:
    """Run the 404 page's script in node against a fake location; return where it sends the browser."""
    script = re.search(r"<script>(.*?)</script>", build_pages.not_found_page(), re.S).group(1)
    harness = (
        "const replaced = [];"
        f"const window = {{ location: {{ origin: 'https://me.github.io', pathname: {json.dumps(path)},"
        " replace: (url) => replaced.push(url) } };"
        + script
        + "console.log(JSON.stringify(replaced[0] || null));"
    )
    out = subprocess.run(["node", "-e", harness], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("path, target", [
    ("/seedcrawl/jobs/abc", "https://me.github.io/seedcrawl/?job=abc"),
    ("/jobs/abc/", "https://me.github.io/?job=abc"),
    ("//evil.example/jobs/abc", "https://me.github.io/evil.example/?job=abc"),
    ("///evil.example/jobs/abc", "https://me.github.io/evil.example/?job=abc"),
    ("/seedcrawl/other", None),
])
def test_404_page_redirects_job_paths_on_this_origin_only(path, target):
    assert redirect_target(path) == target


def test_build_copies_the_how_page_with_a_csp_that_also_allows_its_own_origin(tmp_path):
    out = tmp_path / "site"
    build_pages.main(["--api", "https://api.example.org", "--out", str(out)])
    for name in ("how.html", "how.js", "how.css"):
        assert (out / name).is_file(), name
    (csp,) = re.findall(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', (out / "how.html").read_text())
    assert "connect-src 'self' https://api.example.org;" in csp


def test_build_writes_the_page_facts(tmp_path):
    out = tmp_path / "site"
    build_pages.main(["--api", "https://api.example.org", "--out", str(out)])
    lines = (out / "config.js").read_text().splitlines()
    assert f"window.SEEDCRAWL_FACTS = {json.dumps(page_facts())};" in lines


def test_build_copies_benchmark_results_when_present(tmp_path):
    bench = tmp_path / "bench"
    bench.mkdir()
    (bench / "results.json").write_text('{"runs": []}\n')
    out = tmp_path / "site"
    build_pages.build(ClientConfig(api="https://api.example.org", mode="pages"), out, bench_dir=bench)
    assert (out / "results.json").read_text() == '{"runs": []}\n'


def test_build_leaves_benchmark_results_out_when_absent(tmp_path):
    out = tmp_path / "site"
    build_pages.build(ClientConfig(api="https://api.example.org", mode="pages"), out, bench_dir=tmp_path / "none")
    assert not (out / "results.json").exists()
