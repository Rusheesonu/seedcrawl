"""Build the static site for GitHub Pages from seedcrawl/static.

    uv run python scripts/build_pages.py --api https://api.example.org \\
        [--open] [--example-job ID] [--readme URL] [--out site]

The hosted page calls the API cross-origin, so config.js gets the API's base
URL, and the API's CORS_ORIGINS must list the Pages origin. On Pages the
watch view is index.html?job=<id>; 404.html sends /jobs/<id> links there.
The explainer is how.html; bench/results.json is copied next to it when it
exists.
"""

import argparse
import base64
import hashlib
import re
import shutil
from pathlib import Path
from urllib.parse import urlsplit

from seedcrawl.api import open_limits_from
from seedcrawl.config import Settings
from seedcrawl.pages import BENCH_DIR, JOB_ID, RESULTS_FILE, STATIC_DIR, ClientConfig, page_csp

MARKER = ".nojekyll"
API_BASE = re.compile(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?")
# The README link may carry a #fragment of the same safe characters.
README_URL = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?(#[A-Za-z0-9._~-]*)?")
CHARSET_META = '<meta charset="utf-8">'

# Only ever redirects within this origin: leading slashes are collapsed so a
# path like //evil.example/jobs/x cannot become a protocol-relative URL.
NOT_FOUND_SCRIPT = """
(function () {
  var match = window.location.pathname.match(new RegExp("^(.*)/jobs/([A-Za-z0-9_-]+)/?$"));
  if (!match) return;
  var prefix = match[1].replace(new RegExp("^/+"), "");
  var target = new URL("/" + prefix + (prefix ? "/" : "") + "?job=" + match[2], window.location.origin);
  if (target.origin === window.location.origin) window.location.replace(target.href);
})();
"""

NOT_FOUND_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src '{digest}'; base-uri 'none'">
<title>Not found · seedcrawl</title>
<script>{script}</script>
</head>
<body style="font: 16px/1.5 system-ui, sans-serif; margin: 2rem">
<p>This page does not exist.</p>
</body>
</html>
"""


def api_base(value: str) -> str:
    if not API_BASE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"not an http(s) base URL: {value!r}")
    return value.rstrip("/")


def readme_url(value: str) -> str:
    if not README_URL.fullmatch(value):
        raise argparse.ArgumentTypeError(f"not an https URL: {value!r}")
    return value


def job_id(value: str) -> str:
    if not JOB_ID.fullmatch(value):
        raise argparse.ArgumentTypeError(f"not a job id: {value!r}")
    return value


def not_found_page() -> str:
    digest = base64.b64encode(hashlib.sha256(NOT_FOUND_SCRIPT.encode()).digest()).decode()
    return NOT_FOUND_PAGE.replace("{digest}", f"sha256-{digest}").replace("{script}", NOT_FOUND_SCRIPT)


def with_csp(html: str, connect_src: str) -> str:
    csp = page_csp(connect_src, in_meta=True)
    meta = f'<meta http-equiv="Content-Security-Policy" content="{csp}">'
    return html.replace(CHARSET_META, f"{CHARSET_META}\n{meta}", 1)


def build(config: ClientConfig, out: Path, bench_dir: Path = BENCH_DIR) -> None:
    if out.exists():
        if any(out.iterdir()) and not (out / MARKER).exists():
            raise SystemExit(f"{out} is not empty and is not an earlier build; not replacing it")
        shutil.rmtree(out)
    shutil.copytree(STATIC_DIR, out)
    parts = urlsplit(config.api)
    api_origin = f"{parts.scheme}://{parts.netloc}"
    index, how = out / "index.html", out / "how.html"
    index.write_text(with_csp(index.read_text(), api_origin))
    # The explainer also reads results.json from this site.
    how.write_text(with_csp(how.read_text(), f"'self' {api_origin}"))
    if (bench_dir / RESULTS_FILE).is_file():
        shutil.copyfile(bench_dir / RESULTS_FILE, out / RESULTS_FILE)
    (out / "config.js").write_text(config.script())
    (out / "404.html").write_text(not_found_page())
    # Pages runs Jekyll otherwise, which skips some files. It also marks the
    # directory as a build this script may replace.
    (out / MARKER).touch()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api", required=True, type=api_base, help="the hosted API's base URL")
    parser.add_argument(
        "--open", action="store_true",
        help="the API runs with OPEN_ACCESS: hide the key field and show the OPEN_MAX_* limits from the environment",
    )
    parser.add_argument("--example-job", type=job_id, help="a finished job the start page links to")
    parser.add_argument("--readme", type=readme_url, help="https URL of the README the footer links to")
    parser.add_argument("--out", type=Path, default=Path("site"), help="output directory (default: site)")
    args = parser.parse_args(argv)
    open_limits = open_limits_from(Settings(_env_file=None)) if args.open else None
    config = ClientConfig(api=args.api, mode="pages", open_limits=open_limits,
                          example_job=args.example_job or "", readme=args.readme or "")
    build(config, args.out)
    print(f"built {args.out} for {args.api}")


if __name__ == "__main__":
    main()
