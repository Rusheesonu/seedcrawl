"""Build the static site for GitHub Pages from seedcrawl/static.

    uv run python scripts/build_pages.py --api https://api.example.org [--out site]

The hosted page calls the API cross-origin, so config.js gets the API's base
URL, and the API's CORS_ORIGINS must list the Pages origin. On Pages the
watch view is index.html?job=<id>.
"""

import argparse
import json
import re
import shutil
from pathlib import Path

STATIC_DIR = Path(__file__).parents[1] / "seedcrawl" / "static"
MARKER = ".nojekyll"
API_BASE = re.compile(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?")


def api_base(value: str) -> str:
    if not API_BASE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"not an http(s) base URL: {value!r}")
    return value.rstrip("/")


def build(api: str, out: Path) -> None:
    if out.exists():
        if any(out.iterdir()) and not (out / MARKER).exists():
            raise SystemExit(f"{out} is not empty and is not an earlier build; not replacing it")
        shutil.rmtree(out)
    shutil.copytree(STATIC_DIR, out)
    (out / "config.js").write_text(f"window.SEEDCRAWL_API = {json.dumps(api)};\n")
    # Pages runs Jekyll otherwise, which skips some files. It also marks the
    # directory as a build this script may replace.
    (out / MARKER).touch()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api", required=True, type=api_base, help="the hosted API's base URL")
    parser.add_argument("--out", type=Path, default=Path("site"), help="output directory (default: site)")
    args = parser.parse_args(argv)
    build(args.api, args.out)
    print(f"built {args.out} for {args.api}")


if __name__ == "__main__":
    main()
