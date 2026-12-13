"""The public HTTP API.

Endpoints are plain `def` functions, which FastAPI runs in its threadpool, so
they use the synchronous connection pool. The event stream is the exception:
it polls from an async generator, one short threaded query at a time, and holds
no connection while it sleeps. The API never calls the model; the janitor
starts queued jobs.
"""

import asyncio
import html
import ipaddress
import json
import re
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.background import BackgroundTask
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from seedcrawl import keys, queries
from seedcrawl.guards import (
    RequestGuardMiddleware,
    StreamLimiter,
    http_error,
    validation_error,
)
from seedcrawl.budget import stop_job
from seedcrawl.config import (
    MAX_MINUTES_PER_JOB,
    MAX_PAGES_PER_JOB,
    MAX_SEEDS_PER_JOB,
    MAX_USD_PER_JOB,
    Settings,
)
from seedcrawl.db import pool as open_pool
from seedcrawl.jobs import Budget, JobRejected, OpenLimits, OpenSpendReached, TooManyJobs, create_job
from seedcrawl.pages import AppFiles, ClientConfig, config_response, results_response
from seedcrawl.urls import canonical_url

POLL_SECONDS = 0.5
KEEPALIVE_SECONDS = 15.0
# A stream outlives no job: the longest job plus a margin for settling.
MAX_STREAM_SECONDS = (MAX_MINUTES_PER_JOB + 5) * 60
MAX_SEED_CHARS = 2048
MAX_AUTHORIZATION_CHARS = 256
API_POOL_SIZE = 4
API_POOL_MAX_SIZE = 10
BIGINT_MAX = 2**63 - 1

ABOUT_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"

ABOUT_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>About seedcrawl</title>
<style>body{font:16px/1.6 system-ui,sans-serif;max-width:40rem;margin:2rem auto;padding:0 1rem}</style>
</head>
<body>
<h1>About seedcrawl</h1>
<p>seedcrawl is a small crawler I run to find websites that match a description. Someone gives it a few
starting sites and says what they are looking for, and it follows links outward, reads a few pages from each
new site, and decides whether the site fits.</p>
<p>It respects robots.txt. It fetches one page at a time from any one site and waits between requests, so it
should not load your server. It reads at most a small number of pages per site.</p>
<h2>Blocking it</h2>
<p>Add this to your robots.txt and it will not fetch anything from your site:</p>
<pre>User-agent: seedcrawl
Disallow: /</pre>
<p>For crawls started without a key I keep the requester's IP address only while the crawl runs, to allow one
crawl per address.</p>
<p>How it decides what to fetch and how it judges a site: <a href="/how">How it works</a>.</p>
<p>{contact}</p>
</body>
</html>
"""
NO_CONTACT = "No contact address is set for this copy of seedcrawl. Blocking it in robots.txt, as above, always works."


def about_html(readme_url: str) -> str:
    """The about page, sending problem reports to the README when one is configured."""
    if readme_url.startswith(("https://", "http://")):
        link = html.escape(readme_url, quote=True)
        contact = f'To report a problem with this crawler, see the <a href="{link}">project README</a>.'
    else:
        contact = NO_CONTACT
    return ABOUT_HTML.replace("{contact}", contact)


class BudgetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pages: int = Field(ge=1, le=MAX_PAGES_PER_JOB)
    usd: Decimal = Field(gt=0, le=Decimal(str(MAX_USD_PER_JOB)), decimal_places=4)
    minutes: int = Field(ge=1, le=MAX_MINUTES_PER_JOB)


class DiscoverIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seeds: list[Annotated[str, StringConstraints(max_length=MAX_SEED_CHARS)]] = Field(
        min_length=1, max_length=MAX_SEEDS_PER_JOB
    )
    looking_for: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]
    budget: BudgetIn

    @field_validator("seeds")
    @classmethod
    def canonical_seeds(cls, seeds: list[str]) -> list[str]:
        urls = []
        for seed in seeds:
            url = canonical_url(seed)
            if url is None:
                raise ValueError(f"not an http(s) url: {seed!r}")
            urls.append(url)
        return list(dict.fromkeys(urls))


def get_conn(request: Request) -> Iterator[psycopg.Connection]:
    with request.app.state.pool.connection() as conn:
        yield conn


Conn = Annotated[psycopg.Connection, Depends(get_conn)]


def current_key_id(conn: Conn, authorization: Annotated[str | None, Header()] = None) -> int:
    scheme, _, token = (authorization or "").partition(" ")
    usable = scheme.lower() == "bearer" and token and len(authorization) <= MAX_AUTHORIZATION_CHARS
    key_id = keys.find_key_id(conn, token.strip()) if usable else None
    if key_id is None:
        raise HTTPException(401, "missing or invalid API key", headers={"WWW-Authenticate": "Bearer"})
    return key_id


KeyId = Annotated[int, Depends(current_key_id)]


def client_ip(request: Request, trust_proxy_headers: bool) -> str | None:
    """The caller's address as a key for per-client limits, or None if it is unknown.

    Behind a trusted proxy that is X-Real-IP (Railway's edge sets it), or else
    the last X-Forwarded-For hop, the one the proxy appended; earlier hops are
    whatever the client sent. An IPv4 address mapped into IPv6 is keyed as
    the IPv4 address. Any other IPv6 client is keyed by its /64, which one
    host can usually move around in freely.
    """
    raw = request.client.host if request.client else ""
    if trust_proxy_headers:
        forwarded = [hop.strip() for hop in request.headers.get("x-forwarded-for", "").split(",")]
        raw = request.headers.get("x-real-ip", "").strip() or forwarded[-1] or raw
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if address.version == 6 and address.ipv4_mapped:
        address = address.ipv4_mapped
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


def open_limits_from(settings: Settings) -> OpenLimits:
    return OpenLimits(
        total=settings.open_max_running_jobs,
        pages=settings.open_max_pages,
        usd=settings.open_max_usd,
        minutes=settings.open_max_minutes,
        daily_usd=settings.open_daily_usd_cap,
    )


def create_app(settings: Settings | None = None, pool=None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = app.state.pool is None
        if owned:
            app.state.pool = open_pool(settings.database_url, API_POOL_SIZE, API_POOL_MAX_SIZE)
        yield
        if owned:
            app.state.pool.close()

    app = FastAPI(title="seedcrawl", lifespan=lifespan)
    app.state.pool = pool
    app.state.streams = StreamLimiter(settings.sse_max_streams, settings.sse_max_streams_per_job)
    app.add_exception_handler(StarletteHTTPException, http_error)
    app.add_exception_handler(RequestValidationError, validation_error)
    app.add_middleware(RequestGuardMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "Last-Event-ID"],
    )

    @app.get("/healthz")
    def healthz(request: Request):
        try:
            with request.app.state.pool.connection(timeout=2) as conn:
                conn.execute("SELECT 1")
        except Exception:
            return JSONResponse({"ok": False}, status_code=503)
        return {"ok": True}

    about_page = about_html(settings.readme_url)

    @app.get("/about", response_class=HTMLResponse)
    def about() -> HTMLResponse:
        return HTMLResponse(about_page, headers={"Content-Security-Policy": ABOUT_CSP})

    def discover_key_id(conn: Conn, authorization: Annotated[str | None, Header()] = None) -> int | None:
        """The caller's key; None for a keyless request when open access is on."""
        if settings.open_access and authorization is None:
            return None
        return current_key_id(conn, authorization)

    open_limits = open_limits_from(settings)

    @app.post("/v1/discover", status_code=201)
    def discover(
        body: DiscoverIn,
        request: Request,
        conn: Conn,
        key_id: Annotated[int | None, Depends(discover_key_id)],
    ):
        # Best effort: the worker's budget check is the real guard on spend.
        if queries.spent_today(conn) >= settings.daily_usd_cap:
            raise HTTPException(503, "The daily spend cap is reached. Try again after 00:00 UTC.")
        budget = Budget(body.budget.pages, body.budget.usd, body.budget.minutes)
        try:
            job_id = create_job(
                conn, key_id, body.seeds, body.looking_for, budget,
                client_ip=client_ip(request, settings.trust_proxy_headers),
                open_limits=open_limits,
            )
        except TooManyJobs as exc:
            raise HTTPException(429, str(exc)) from exc
        except OpenSpendReached as exc:
            raise HTTPException(503, str(exc)) from exc
        except JobRejected as exc:
            raise HTTPException(422, str(exc)) from exc
        return {
            "job_id": job_id,
            "watch_url": f"{settings.watch_url_base}/jobs/{job_id}",
            "status": "queued",
        }

    @app.get("/v1/jobs/{job_id}")
    def job_status(job_id: str, conn: Conn):
        job = _existing_job(conn, job_id)
        counts = queries.domain_counts(conn, job_id)
        counters = {
            "pages_fetched": job["pages_fetched"],
            "candidates": counts.get("candidate", 0) + counts.get("judging", 0),
            "relevant": counts.get("relevant", 0),
            "irrelevant": counts.get("irrelevant", 0),
            "blocked": counts.get("blocked", 0),
            "unreadable": counts.get("unreadable", 0),
            "error": counts.get("error", 0),
        }
        curve = queries.curve_points(conn, job_id)
        if job["status"] in queries.FINISHED:
            curve.append({"pages": job["pages_fetched"], "relevant": counters["relevant"]})
        return {
            "status": job["status"],
            "stop_reason": job["stop_reason"],
            "settled": job["settled"],
            "looking_for": job["looking_for"],
            "seeds": job["seeds"],
            "budget": {"pages": job["pages"], "usd": str(job["usd"]), "minutes": job["minutes"]},
            "counters": counters,
            "usd_spent": str(job["usd_spent"]),
            "curve": curve,
            "started_at": job["started_at"],
            "finished_at": job["finished_at"],
        }

    @app.get("/v1/jobs/{job_id}/domains")
    def job_domains(
        job_id: str,
        conn: Conn,
        status: Annotated[str, Query(pattern="^(" + "|".join(queries.DOMAIN_STATUSES) + ")$")] = "relevant",
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        _existing_job(conn, job_id)
        items, total = queries.list_domains(conn, job_id, status, limit, offset)
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    @app.post("/v1/jobs/{job_id}/stop")
    def stop(job_id: str, conn: Conn, key_id: KeyId):
        job = _existing_job(conn, job_id)
        if job["api_key_id"] != key_id:
            raise HTTPException(403, "this job belongs to another key")
        stop_job(conn, job_id, "stopped", "user_stop")
        current = queries.job_row(conn, job_id)
        return {"status": current["status"], "stop_reason": current["stop_reason"]}

    @app.get("/v1/jobs/{job_id}/events")
    async def job_events(
        job_id: str,
        request: Request,
        last_event_id: Annotated[str | None, Header()] = None,
        after: str | None = None,
    ):
        pool = request.app.state.pool
        if not await asyncio.to_thread(_job_exists, pool, job_id):
            raise HTTPException(404, "unknown job")
        limiter: StreamLimiter = request.app.state.streams
        if not limiter.acquire(job_id):
            raise HTTPException(503, "Too many event streams are open. Retry shortly.")
        release = _once(lambda: limiter.release(job_id))
        return StreamingResponse(
            # A browser reconnect sends Last-Event-ID; ?after= is for a fresh
            # EventSource resuming where an earlier one stopped.
            _event_stream(pool, job_id, _parse_cursor(last_event_id or after), release),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            background=BackgroundTask(release),
        )

    client_config = ClientConfig(
        api="", mode="api", open_limits=open_limits if settings.open_access else None,
        example_job=settings.example_job, readme=settings.readme_url,
    )

    # Also under /jobs/, where the watch page's relative path points.
    @app.get("/config.js", include_in_schema=False)
    @app.get("/jobs/config.js", include_in_schema=False)
    def config_js():
        return config_response(client_config)

    # Benchmark results for the explainer page; 404 until a run is committed.
    @app.get("/results.json", include_in_schema=False)
    def results_json():
        return results_response()

    # Last, so every API route above wins over a file of the same name.
    app.mount("/", AppFiles(), name="app")
    return app


def _existing_job(conn: psycopg.Connection, job_id: str) -> dict:
    job = queries.job_row(conn, job_id)
    if job is None:
        raise HTTPException(404, "unknown job")
    return job


def _job_exists(pool, job_id: str) -> bool:
    with pool.connection() as conn:
        return queries.job_row(conn, job_id) is not None


def _parse_cursor(cursor: str | None) -> int:
    """The Last-Event-ID or ?after= as an event id; anything that is not a valid bigint means start over."""
    if cursor and re.fullmatch(r"[0-9]{1,19}", cursor):
        return min(int(cursor), BIGINT_MAX)
    return 0


def _once(fn):
    done = False

    def run() -> None:
        nonlocal done
        if not done:
            done = True
            fn()

    return run


def _poll(pool, job_id: str, cursor: int) -> tuple[list[tuple[int, str, dict]], bool]:
    """New events after the cursor, and whether the job is settled when there are none."""
    with pool.connection() as conn:
        events = queries.events_after(conn, job_id, cursor)
        return events, (not events and queries.is_settled(conn, job_id))


async def _event_stream(pool, job_id: str, cursor: int, release) -> AsyncIterator[str]:
    """Yield server-sent events after `cursor`.

    Ends after job_settled is sent, when a poll finds nothing new and the job
    is already settled (a client reconnecting past job_settled), or at
    MAX_STREAM_SECONDS.
    """
    started = last_sent = time.monotonic()
    try:
        while time.monotonic() - started < MAX_STREAM_SECONDS:
            events, settled = await asyncio.to_thread(_poll, pool, job_id, cursor)
            for event_id, event_type, payload in events:
                cursor = event_id
                last_sent = time.monotonic()
                yield f"id: {event_id}\nevent: {event_type}\ndata: {json.dumps(payload)}\n\n"
                if event_type == "job_settled":
                    return
            if settled:
                return
            if time.monotonic() - last_sent >= KEEPALIVE_SECONDS:
                last_sent = time.monotonic()
                yield ": keepalive\n\n"
            await asyncio.sleep(POLL_SECONDS)
    finally:
        release()
