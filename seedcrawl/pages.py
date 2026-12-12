"""The single-page app in seedcrawl/static: the start form at / and the watch view at /jobs/{id}.

The API serves it here; scripts/build_pages.py builds the same files for a
static host. Both write config.js from ClientConfig.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from starlette.responses import RedirectResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from seedcrawl.jobs import OpenLimits

STATIC_DIR = Path(__file__).with_name("static")
JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Small files that change with every deploy: always revalidate them.
REVALIDATED = {"index.html", "app.js", "app.css", "config.js"}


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
            },
            "SEEDCRAWL_EXAMPLE_JOB": self.example_job,
            "SEEDCRAWL_README": self.readme,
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


class AppFiles(StaticFiles):
    """The app's files, with index.html for /jobs/{id}.

    The page uses relative asset paths so the same files also work from a
    static host. Under /jobs/ those paths resolve to /jobs/app.js and so on,
    so assets are served there as well as at the root.
    """

    def __init__(self) -> None:
        super().__init__(directory=STATIC_DIR, html=True)

    async def get_response(self, path: str, scope: Scope) -> Response:
        head, _, rest = path.partition("/")
        if head == "jobs" and JOB_ID.fullmatch(rest) and scope["path"].endswith("/"):
            return _without_slash(rest, scope)
        if head == "jobs" and rest:
            path = "index.html" if JOB_ID.fullmatch(rest) else rest
        response = await super().get_response(path, scope)
        name = Path(path).name or "index.html"
        if name in REVALIDATED:
            response.headers["Cache-Control"] = "no-cache"
        if response.media_type == "text/html":
            response.headers["Content-Security-Policy"] = PAGE_CSP
        return response


def _without_slash(job_id: str, scope: Scope) -> RedirectResponse:
    """/jobs/{id}/ would resolve the page's relative assets one level too deep."""
    query = scope.get("query_string", b"").decode("latin-1")
    url = f"/jobs/{job_id}" + (f"?{query}" if query else "")
    return RedirectResponse(url, status_code=308)
