"""Serves the single-page app in seedcrawl/static: the start form at / and the watch view at /jobs/{id}."""

import re
from pathlib import Path

from starlette.staticfiles import StaticFiles
from starlette.types import Scope

STATIC_DIR = Path(__file__).with_name("static")
JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

PAGE_CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' https://fonts.googleapis.com",
    "font-src https://fonts.gstatic.com",
    "img-src 'self' data:",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors 'none'",
])


class AppFiles(StaticFiles):
    """The app's files, with index.html for /jobs/{id}.

    The page uses relative asset paths so the same files also work from a
    static host. Under /jobs/ those paths resolve to /jobs/app.js and so on,
    so assets are served there as well as at the root.
    """

    def __init__(self) -> None:
        super().__init__(directory=STATIC_DIR, html=True)

    async def get_response(self, path: str, scope: Scope):
        head, _, rest = path.partition("/")
        if head == "jobs" and rest:
            path = "index.html" if JOB_ID.fullmatch(rest) else rest
        response = await super().get_response(path, scope)
        if response.media_type == "text/html":
            response.headers["Content-Security-Policy"] = PAGE_CSP
        return response
