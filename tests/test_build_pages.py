"""scripts/build_pages.py turns seedcrawl/static into a site for GitHub Pages."""

import pytest

from scripts import build_pages


def test_build_copies_the_app_and_writes_the_api_base(tmp_path):
    out = tmp_path / "site"
    build_pages.main(["--api", "https://api.example.org/", "--out", str(out)])
    for name in ("index.html", "app.js", "app.css", "config.js", "vendor/d3-force.min.js"):
        assert (out / name).is_file(), name
    assert (out / "config.js").read_text().strip() == 'window.SEEDCRAWL_API = "https://api.example.org";'
    assert (out / ".nojekyll").is_file()


def test_build_can_link_the_readme(tmp_path):
    out = tmp_path / "site"
    readme = "https://github.com/someone/seedcrawl/blob/main/README.md"
    build_pages.main(["--api", "https://api.example.org", "--readme", readme, "--out", str(out)])
    assert f'window.SEEDCRAWL_README = "{readme}";' in (out / "config.js").read_text()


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
