"""The pages in seedcrawl/static: the start form at /, the watch view at
/jobs/{id} and the explainer at /how.

The API serves them here; scripts/build_pages.py builds the same files for a
static host. Both write config.js from ClientConfig.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, RedirectResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from seedcrawl import config, fetch, frontier, judge, priority
from seedcrawl.crawl import CURVE_EVERY_PAGES, SIMHASH_MIN_WORDS, CrawlSettings
from seedcrawl.jobs import OpenLimits
from seedcrawl.netguard import ALLOWED_PORTS

STATIC_DIR = Path(__file__).with_name("static")
# bench/report.py writes results.json here. The explainer shows it when it exists.
BENCH_DIR = Path(__file__).parents[1] / "bench"
RESULTS_FILE = "results.json"
JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Small files that change with every deploy: always revalidate them.
REVALIDATED = {"index.html", "app.js", "app.css", "how.html", "how.js", "how.css", "config.js"}


def page_csp(connect_src: str, script_src: str = "'self'", *, in_meta: bool = False) -> str:
    """The page's Content-Security-Policy. A <meta> policy cannot carry frame-ancestors."""
    directives = [
        "default-src 'self'",
        f"script-src {script_src}",
        "style-src 'self' https://fonts.googleapis.com",
        "font-src https://fonts.gstatic.com",
        "img-src 'self' data:",
        f"connect-src {connect_src}",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'none'",
    ]
    if not in_meta:
        directives.append("frame-ancestors 'none'")
    return "; ".join(directives)


PAGE_CSP = page_csp("'self'")


def page_facts() -> dict:
    """The settings the explainer quotes, read from the code that uses them."""
    crawl = CrawlSettings()
    inlink_full_at = next(n for n in range(1, 1000) if priority.inlink_score(n) >= 1.0)
    return {
        "judge_model": config.JUDGE_MODEL,
        "usd_per_mtok": {"input": config.HAIKU_INPUT_USD_PER_MTOK, "output": config.HAIKU_OUTPUT_USD_PER_MTOK},
        "weights": {"anchor": config.W_ANCHOR, "parent": config.W_PARENT,
                    "inlink": config.W_INLINK, "hops": config.W_HOPS},
        "max_hops": config.MAX_HOPS,
        "inlink_full_at": inlink_full_at,
        "anchor_full_share": priority.FULL_SCORE_SHARE,
        "phrase_weight": priority.PHRASE_WEIGHT,
        "max_terms": priority.MAX_TERMS,
        "host_delay_seconds": config.HOST_DELAY_SECONDS,
        "max_pages_per_domain": config.MAX_PAGES_PER_DOMAIN,
        "min_readable_chars": judge.MIN_READABLE_CHARS,
        "max_page_chars": judge.MAX_PAGE_CHARS,
        "max_reason_words": judge.MAX_REASON_WORDS,
        "simhash_min_words": SIMHASH_MIN_WORDS,
        "lease_seconds": crawl.lease_seconds,
        "renew_every_seconds": crawl.lease_seconds / 3,
        "janitor_interval_seconds": crawl.janitor_interval,
        "max_attempts": frontier.MAX_ATTEMPTS,
        "max_reap_attempts": frontier.MAX_REAP_ATTEMPTS,
        "robots_ttl_seconds": fetch.ROBOTS_TTL_SECONDS,
        "fetch_timeout_seconds": fetch.TIMEOUT_SECONDS,
        "max_redirects": fetch.MAX_REDIRECTS,
        "max_body_bytes": fetch.MAX_BODY_BYTES,
        "allowed_ports": sorted(ALLOWED_PORTS.values()),
        "curve_every_pages": CURVE_EVERY_PAGES,
        "limits": {
            "seeds": config.MAX_SEEDS_PER_JOB,
            "pages": config.MAX_PAGES_PER_JOB,
            "usd": f"{config.MAX_USD_PER_JOB:.2f}",
            "minutes": config.MAX_MINUTES_PER_JOB,
            "running_jobs_per_key": config.MAX_RUNNING_JOBS_PER_KEY,
        },
    }


@dataclass(frozen=True)
class ClientConfig:
    """What config.js tells the page: where the API is and what to show on the start view."""

    api: str
    mode: str
    # Set when the API takes keyless requests: their per-crawl budget limits.
    open_limits: OpenLimits | None = None
    example_job: str = ""
    readme: str = ""

    def script(self) -> str:
        limits = self.open_limits
        values = {
            "SEEDCRAWL_API": self.api,
            "SEEDCRAWL_MODE": self.mode,
            "SEEDCRAWL_OPEN": limits is not None,
            "SEEDCRAWL_OPEN_LIMITS": limits and {
                "pages": limits.pages, "usd": f"{limits.usd:.2f}", "minutes": limits.minutes,
                "running": limits.total, "per_address": limits.per_client, "daily_usd": f"{limits.daily_usd:.2f}",
            },
            "SEEDCRAWL_EXAMPLE_JOB": self.example_job,
            "SEEDCRAWL_README": self.readme,
            "SEEDCRAWL_FACTS": page_facts(),
        }
        required = {"SEEDCRAWL_API", "SEEDCRAWL_MODE", "SEEDCRAWL_OPEN"}
        # json.dumps escapes quotes and, with ensure_ascii, line separators.
        return "".join(
            f"window.{name} = {json.dumps(value)};\n"
            for name, value in values.items()
            if value or name in required
        )


def config_response(config: ClientConfig) -> Response:
    return Response(config.script(), media_type="text/javascript", headers={"Cache-Control": "no-cache"})


def results_response() -> FileResponse:
    """The benchmark results from BENCH_DIR, or 404 while there are none."""
    path = BENCH_DIR / RESULTS_FILE
    if not path.is_file():
        raise HTTPException(404, "no benchmark results yet")
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


class AppFiles(StaticFiles):
    """The app's files, with index.html for /jobs/{id} and how.html for /how.

    The page uses relative asset paths so the same files also work from a
    static host. Under /jobs/ those paths resolve to /jobs/app.js and so on,
    so assets are served there as well as at the root.
    """

    def __init__(self) -> None:
        super().__init__(directory=STATIC_DIR, html=True)

    async def get_response(self, path: str, scope: Scope) -> Response:
        head, _, rest = path.partition("/")
        if head == "jobs" and JOB_ID.fullmatch(rest) and scope["path"].endswith("/"):
            return _without_slash(f"/jobs/{rest}", scope)
        if path == "how":
            if scope["path"].endswith("/"):
                return _without_slash("/how", scope)
            path = "how.html"
        if head == "jobs" and rest:
            path = "index.html" if JOB_ID.fullmatch(rest) else rest
        response = await super().get_response(path, scope)
        name = Path(path).name or "index.html"
        if name in REVALIDATED:
            response.headers["Cache-Control"] = "no-cache"
        if response.media_type == "text/html":
            response.headers["Content-Security-Policy"] = PAGE_CSP
        return response


def _without_slash(url: str, scope: Scope) -> RedirectResponse:
    """/jobs/{id}/ and /how/ would resolve the page's relative assets one level too deep."""
    query = scope.get("query_string", b"").decode("latin-1")
    url += f"?{query}" if query else ""
    return RedirectResponse(url, status_code=308)
