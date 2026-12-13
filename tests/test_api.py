"""The HTTP API against real Postgres, called in process through httpx's ASGI transport."""

import json
import threading
from decimal import Decimal

import httpx
import pytest

from seedcrawl import db, jobs, keys
from seedcrawl.api import create_app
from seedcrawl.config import Settings
from seedcrawl.jobs import Budget
from seedcrawl.llm import ToolResult

ALLOWED_ORIGIN = "https://ui.example.org"
BODY = {
    "seeds": ["https://lanternhq.com/"],
    "looking_for": "independent coffee roasters",
    "budget": {"pages": 100, "usd": "0.50", "minutes": 5},
}
OPEN_BODY = {**BODY, "budget": {"pages": 100, "usd": "0.20", "minutes": 5}}


class ExpandingCaller:
    async def tool_call(self, *, system, prompt, tool, max_tokens):
        return ToolResult({"terms": ["coffee", "roaster"]}, 0.0)


@pytest.fixture
def settings(_schema_ready):
    return Settings(
        _env_file=None,
        database_url=_schema_ready,
        cors_origins=ALLOWED_ORIGIN,
        public_base_url="https://api.example.org",
        watch_base_url="https://ui.example.org/watch",
        daily_usd_cap=Decimal("10"),
    )


@pytest.fixture
def pool(_schema_ready, conn):
    pool = db.pool(_schema_ready, size=2)
    yield pool
    pool.close()


@pytest.fixture
def app(settings, pool):
    return create_app(settings, pool)


@pytest.fixture
async def client(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://api") as http:
        yield http


@pytest.fixture
def key(conn):
    return keys.create_key(conn, "tests")


def auth(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def make_job(conn, key: str | None = None, seeds=("https://lanternhq.com/",)) -> str:
    key_id = keys.find_key_id(conn, key) if key else None
    return jobs.create_job(conn, key_id, list(seeds), "coffee roasters", Budget(100, Decimal("1"), 5))


def add_domain(conn, job_id, domain, status="relevant", hops=1, confidence=0.9, is_list=False):
    conn.execute(
        """
        INSERT INTO domains (job_id, domain, status, confidence, reason, found_from, hops, is_list)
        VALUES (%s, %s, %s, %s, 'sells beans', 'lanternhq.com', %s, %s)
        """,
        (job_id, domain, status, confidence, hops, is_list),
    )


def parse_sse(text: str) -> list[dict]:
    frames = []
    for block in text.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        if fields:
            frames.append(fields)
    return frames


# keys


def test_create_key_stores_only_the_hash(conn):
    key = keys.create_key(conn, "demo")
    assert key.startswith("sc_") and len(key) > 40
    stored = conn.execute("SELECT name, key_hash FROM api_keys").fetchall()
    assert stored == [("demo", keys.hash_key(key))]
    assert key not in stored[0]


def test_find_key_id_rejects_unknown_keys(conn):
    key = keys.create_key(conn, "demo")
    assert keys.find_key_id(conn, key) == 1
    assert keys.find_key_id(conn, key + "x") is None


def test_list_keys_never_shows_the_hash(conn):
    keys.create_key(conn, "demo")
    (row,) = keys.list_keys(conn)
    assert set(row) == {"id", "name", "created_at"}


def test_cli_create_prints_the_key_once(monkeypatch, capsys, settings, conn):
    monkeypatch.setenv("DATABASE_URL", settings.database_url)
    keys.main(["create", "--name", "cli"])
    printed = capsys.readouterr().out.strip()
    assert keys.find_key_id(conn, printed) == 1


# discover


async def test_discover_creates_a_queued_job(client, conn, key):
    response = await client.post("/v1/discover", json=BODY, headers=auth(key))
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "queued"
    assert body["watch_url"] == f"https://ui.example.org/watch/jobs/{body['job_id']}"
    status = (await client.get(f"/v1/jobs/{body['job_id']}")).json()
    assert status["status"] == "queued"


async def test_created_job_runs_after_start_job(client, conn, key):
    job_id = (await client.post("/v1/discover", json=BODY, headers=auth(key))).json()["job_id"]
    assert await jobs.start_job(conn, job_id, ExpandingCaller(), Decimal("10"))
    assert (await client.get(f"/v1/jobs/{job_id}")).json()["status"] == "running"


async def test_discover_canonicalises_and_dedupes_seeds(client, conn, key):
    body = {**BODY, "seeds": ["HTTPS://LanternHQ.com", "https://lanternhq.com/"]}
    job_id = (await client.post("/v1/discover", json=body, headers=auth(key))).json()["job_id"]
    seeds = (await client.get(f"/v1/jobs/{job_id}")).json()["seeds"]
    assert seeds == ["https://lanternhq.com/"]


async def test_discover_strips_looking_for(client, key):
    body = {**BODY, "looking_for": "  coffee roasters \n"}
    job_id = (await client.post("/v1/discover", json=body, headers=auth(key))).json()["job_id"]
    assert (await client.get(f"/v1/jobs/{job_id}")).json()["looking_for"] == "coffee roasters"


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer sc_nope"}, {"Authorization": "Basic abc"}])
async def test_discover_needs_a_valid_key(client, headers):
    response = await client.post("/v1/discover", json=BODY, headers=headers)
    assert response.status_code == 401


@pytest.mark.parametrize(
    "patch",
    [
        {"seeds": []},
        {"seeds": [f"https://site{i}.com" for i in range(21)]},
        {"seeds": ["ftp://lanternhq.com/"]},
        {"seeds": ["not a url"]},
        {"seeds": ["http://localhost/"]},
        {"looking_for": "ab"},
        {"looking_for": "x" * 301},
        {"looking_for": "   a   "},
        {"budget": {"pages": 0, "usd": "1", "minutes": 5}},
        {"budget": {"pages": 5001, "usd": "1", "minutes": 5}},
        {"budget": {"pages": 10, "usd": "0", "minutes": 5}},
        {"budget": {"pages": 10, "usd": "3.01", "minutes": 5}},
        {"budget": {"pages": 10, "usd": "1", "minutes": 0}},
        {"budget": {"pages": 10, "usd": "1", "minutes": 31}},
        {"budget": {"pages": 10, "usd": "1", "minutes": 5, "extra": 1}},
        {"surprise": True},
    ],
)
async def test_discover_rejects_invalid_bodies(client, key, patch):
    response = await client.post("/v1/discover", json={**BODY, **patch}, headers=auth(key))
    assert response.status_code == 422


async def test_discover_accepts_the_limits(client, key):
    body = {
        "seeds": [f"https://site{i}.com" for i in range(20)],
        "looking_for": "abc",
        "budget": {"pages": 5000, "usd": "3.00", "minutes": 30},
    }
    assert (await client.post("/v1/discover", json=body, headers=auth(key))).status_code == 201


async def test_discover_allows_two_active_jobs_per_key(client, key):
    for _ in range(2):
        assert (await client.post("/v1/discover", json=BODY, headers=auth(key))).status_code == 201
    response = await client.post("/v1/discover", json=BODY, headers=auth(key))
    assert response.status_code == 429


async def test_a_finished_job_frees_a_slot(client, conn, key):
    ids = [(await client.post("/v1/discover", json=BODY, headers=auth(key))).json()["job_id"] for _ in range(2)]
    await client.post(f"/v1/jobs/{ids[0]}/stop", headers=auth(key))
    assert (await client.post("/v1/discover", json=BODY, headers=auth(key))).status_code == 201


async def test_discover_is_refused_when_the_daily_cap_is_spent(client, conn, key):
    conn.execute("INSERT INTO spend_daily (day, usd) VALUES ((now() AT TIME ZONE 'utc')::date, 10)")
    response = await client.post("/v1/discover", json=BODY, headers=auth(key))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "unavailable"
    assert "daily" in response.json()["error"]["message"]


# open access


@pytest.fixture
async def open_client_for(settings, pool):
    clients = []

    async def make(trust_proxy_headers=False, client_ip="10.0.0.1", **extra):
        open_settings = settings.model_copy(update={
            "open_access": True, "trust_proxy_headers": trust_proxy_headers, **extra,
        })
        transport = httpx.ASGITransport(app=create_app(open_settings, pool), client=(client_ip, 1234))
        http = httpx.AsyncClient(transport=transport, base_url="http://api")
        clients.append(http)
        return http

    yield make
    for http in clients:
        await http.aclose()


async def test_open_access_accepts_requests_without_a_key(open_client_for, conn):
    client = await open_client_for()
    response = await client.post("/v1/discover", json=OPEN_BODY)
    assert response.status_code == 201
    key_id = conn.execute("SELECT api_key_id FROM jobs WHERE id = %s", (response.json()["job_id"],)).fetchone()[0]
    assert key_id is None


async def test_open_access_still_takes_a_key_and_refuses_a_bad_one(open_client_for, key):
    client = await open_client_for()
    assert (await client.post("/v1/discover", json=OPEN_BODY, headers=auth(key))).status_code == 201
    assert (await client.post("/v1/discover", json=OPEN_BODY, headers={"Authorization": "Bearer sc_nope"})).status_code == 401


async def test_closed_access_needs_a_key(client):
    assert (await client.post("/v1/discover", json=OPEN_BODY)).status_code == 401


async def test_open_access_allows_one_active_job_per_client(open_client_for):
    client = await open_client_for()
    assert (await client.post("/v1/discover", json=OPEN_BODY)).status_code == 201
    second = await client.post("/v1/discover", json=OPEN_BODY)
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "too_many_jobs"


async def test_open_access_caps_active_jobs_in_total(open_client_for):
    for ip in ("10.0.0.1", "10.0.0.2"):
        client = await open_client_for(client_ip=ip)
        assert (await client.post("/v1/discover", json=OPEN_BODY)).status_code == 201
    third = await (await open_client_for(client_ip="10.0.0.3")).post("/v1/discover", json=OPEN_BODY)
    assert third.status_code == 429
    assert third.json()["error"]["message"] == "Two open crawls are already running. Try again in a few minutes."


async def test_a_finished_open_job_frees_its_slot(open_client_for, conn):
    client = await open_client_for()
    job_id = (await client.post("/v1/discover", json=OPEN_BODY)).json()["job_id"]
    conn.execute("UPDATE jobs SET status = 'done' WHERE id = %s", (job_id,))
    assert (await client.post("/v1/discover", json=OPEN_BODY)).status_code == 201


async def test_forwarded_for_is_ignored_unless_trusted(open_client_for):
    untrusted = await open_client_for()
    assert (await untrusted.post("/v1/discover", json=OPEN_BODY, headers={"X-Forwarded-For": "1.1.1.1"})).status_code == 201
    response = await untrusted.post("/v1/discover", json=OPEN_BODY, headers={"X-Forwarded-For": "2.2.2.2"})
    assert response.status_code == 429


async def post_from(client, headers):
    return (await client.post("/v1/discover", json=OPEN_BODY, headers=headers)).status_code


async def test_trusted_forwarded_for_uses_the_hop_our_proxy_appended(open_client_for):
    proxied = await open_client_for(trust_proxy_headers=True, client_ip="10.9.9.9")
    assert await post_from(proxied, {"X-Forwarded-For": "6.6.6.6, 1.1.1.1"}) == 201
    # A forged leftmost hop does not make the same client look new.
    assert await post_from(proxied, {"X-Forwarded-For": "7.7.7.7, 1.1.1.1"}) == 429
    assert await post_from(proxied, {"X-Forwarded-For": "1.1.1.1, 2.2.2.2"}) == 201


async def test_trusted_x_real_ip_wins_over_forwarded_for(open_client_for):
    proxied = await open_client_for(trust_proxy_headers=True, client_ip="10.9.9.9")
    assert await post_from(proxied, {"X-Real-IP": "1.1.1.1", "X-Forwarded-For": "2.2.2.2"}) == 201
    assert await post_from(proxied, {"X-Real-IP": "1.1.1.1", "X-Forwarded-For": "3.3.3.3"}) == 429


async def test_ipv6_clients_are_one_client_per_64(open_client_for):
    proxied = await open_client_for(trust_proxy_headers=True)
    assert await post_from(proxied, {"X-Real-IP": "2001:db8:1:2::1"}) == 201
    assert await post_from(proxied, {"X-Real-IP": "2001:db8:1:2:ffff::9"}) == 429
    assert await post_from(proxied, {"X-Real-IP": "2001:db8:1:3::1"}) == 201


async def test_ipv4_mapped_ipv6_clients_are_keyed_by_their_ipv4_address(open_client_for):
    proxied = await open_client_for(trust_proxy_headers=True)
    assert await post_from(proxied, {"X-Real-IP": "::ffff:1.2.3.4"}) == 201
    assert await post_from(proxied, {"X-Real-IP": "1.2.3.4"}) == 429
    assert await post_from(proxied, {"X-Real-IP": "::ffff:5.6.7.8"}) == 201


async def test_open_job_is_refused_when_the_client_address_is_unknown(open_client_for, conn):
    proxied = await open_client_for(trust_proxy_headers=True)
    response = await proxied.post("/v1/discover", json=OPEN_BODY, headers={"X-Real-IP": "not an address"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0


@pytest.mark.parametrize("budget", [
    {"pages": 301, "usd": "0.20", "minutes": 5},
    {"pages": 100, "usd": "0.26", "minutes": 5},
    {"pages": 100, "usd": "0.20", "minutes": 11},
])
async def test_open_jobs_have_smaller_budgets(open_client_for, budget):
    response = await (await open_client_for()).post("/v1/discover", json={**OPEN_BODY, "budget": budget})
    assert response.status_code == 422
    assert response.json()["error"]["message"] == (
        "Crawls without a key are limited to 300 pages, $0.25 and 10 minutes."
    )


async def test_open_budget_limits_do_not_apply_to_keys(open_client_for, key):
    response = await (await open_client_for()).post("/v1/discover", json=BODY, headers=auth(key))
    assert response.status_code == 201


async def test_open_jobs_have_their_own_daily_cap(open_client_for, conn, key):
    keyed = make_job(conn, key)
    conn.execute("UPDATE jobs SET usd_spent = 5 WHERE id = %s", (keyed,))
    client = await open_client_for(client_ip="10.0.0.1")
    first = (await client.post("/v1/discover", json=OPEN_BODY)).json()["job_id"]
    conn.execute("UPDATE jobs SET usd_spent = 2.00, status = 'done' WHERE id = %s", (first,))
    response = await (await open_client_for(client_ip="10.0.0.2")).post("/v1/discover", json=OPEN_BODY)
    assert response.status_code == 503
    assert response.json()["error"]["message"] == (
        "Today's budget for crawls without a key is spent. Try again after 00:00 UTC."
    )


async def test_finishing_an_open_job_forgets_its_address(open_client_for, conn):
    from seedcrawl.budget import stop_job

    job_id = (await (await open_client_for()).post("/v1/discover", json=OPEN_BODY)).json()["job_id"]
    assert conn.execute("SELECT client_ip FROM jobs WHERE id = %s", (job_id,)).fetchone()[0] == "10.0.0.1"
    stop_job(conn, job_id, "done", "budget_pages")
    assert conn.execute("SELECT client_ip FROM jobs WHERE id = %s", (job_id,)).fetchone()[0] is None


async def test_open_access_respects_the_daily_cap(open_client_for, conn):
    conn.execute("INSERT INTO spend_daily (day, usd) VALUES ((now() AT TIME ZONE 'utc')::date, 10)")
    response = await (await open_client_for()).post("/v1/discover", json=OPEN_BODY)
    assert response.status_code == 503


# job status


async def test_unknown_job_is_404(client):
    for path in ("/v1/jobs/nope", "/v1/jobs/nope/domains", "/v1/jobs/nope/events"):
        assert (await client.get(path)).status_code == 404


async def test_job_status_counts_discovered_domains_only(client, conn):
    job_id = make_job(conn)
    for i, status in enumerate(["relevant", "relevant", "irrelevant", "blocked", "unreadable",
                                "error", "candidate", "judging"]):
        add_domain(conn, job_id, f"d{i}.com", status)
    conn.execute("UPDATE jobs SET pages_fetched = 7, usd_spent = 0.012 WHERE id = %s", (job_id,))
    body = (await client.get(f"/v1/jobs/{job_id}")).json()
    assert body["counters"] == {
        "pages_fetched": 7, "candidates": 2, "relevant": 2,
        "irrelevant": 1, "blocked": 1, "unreadable": 1, "error": 1,
    }
    assert body["usd_spent"] == "0.012000"
    assert body["budget"] == {"pages": 100, "usd": "1.0000", "minutes": 5}
    assert body["settled"] is False and body["finished_at"] is None


async def test_curve_ends_with_a_final_point_when_finished(client, conn):
    from seedcrawl.budget import stop_job

    job_id = make_job(conn)
    add_domain(conn, job_id, "a.com")
    db.emit_event(conn, job_id, "curve", {"pages": 50, "relevant": 0})
    running = (await client.get(f"/v1/jobs/{job_id}")).json()
    assert running["curve"] == [{"pages": 50, "relevant": 0}]
    conn.execute("UPDATE jobs SET pages_fetched = 63 WHERE id = %s", (job_id,))
    stop_job(conn, job_id, "done", "budget_pages")
    done = (await client.get(f"/v1/jobs/{job_id}")).json()
    assert done["curve"] == [{"pages": 50, "relevant": 0}, {"pages": 63, "relevant": 1}]
    assert done["stop_reason"] == "budget_pages"


# domains


async def test_domains_lists_relevant_discoveries_only(client, conn):
    job_id = make_job(conn)
    add_domain(conn, job_id, "b.com", is_list=True)
    add_domain(conn, job_id, "a.com")
    add_domain(conn, job_id, "no.com", status="irrelevant")
    body = (await client.get(f"/v1/jobs/{job_id}/domains")).json()
    assert [item["domain"] for item in body["items"]] == ["b.com", "a.com"]
    assert body["items"][0] == {
        "domain": "b.com", "score": 0.9, "reason": "sells beans", "found_from": "lanternhq.com",
        "hops": 1, "first_seen": body["items"][0]["first_seen"], "is_list": True, "inlinks": 0,
    }
    assert body["total"] == 2


async def test_domains_carry_relevant_inlinks(client, conn):
    job_id = make_job(conn)
    add_domain(conn, job_id, "a.com")
    conn.execute("UPDATE domains SET inlinks_relevant = 3 WHERE domain = 'a.com'")
    (item,) = (await client.get(f"/v1/jobs/{job_id}/domains")).json()["items"]
    assert item["inlinks"] == 3


async def test_domains_status_filter(client, conn):
    job_id = make_job(conn)
    add_domain(conn, job_id, "no.com", status="irrelevant")
    items = (await client.get(f"/v1/jobs/{job_id}/domains?status=irrelevant")).json()["items"]
    assert [item["domain"] for item in items] == ["no.com"]
    assert (await client.get(f"/v1/jobs/{job_id}/domains?status=bogus")).status_code == 422


async def test_domains_pagination_is_stable(client, conn):
    job_id = make_job(conn)
    for name in "edcba":
        add_domain(conn, job_id, f"{name}.com")
    conn.execute("UPDATE domains SET first_seen = now() WHERE job_id = %s", (job_id,))
    pages = [
        (await client.get(f"/v1/jobs/{job_id}/domains?limit=2&offset={offset}")).json()
        for offset in (0, 2, 4)
    ]
    names = [item["domain"] for page in pages for item in page["items"]]
    assert names == ["a.com", "b.com", "c.com", "d.com", "e.com"]
    assert pages[0]["total"] == 5


@pytest.mark.parametrize("query", ["limit=0", "limit=501", "offset=-1"])
async def test_domains_rejects_bad_paging(client, conn, query):
    job_id = make_job(conn)
    assert (await client.get(f"/v1/jobs/{job_id}/domains?{query}")).status_code == 422


# stop


async def test_stop_is_owner_only_and_idempotent(client, conn, key):
    other = keys.create_key(conn, "other")
    job_id = make_job(conn, key)
    assert (await client.post(f"/v1/jobs/{job_id}/stop")).status_code == 401
    assert (await client.post(f"/v1/jobs/{job_id}/stop", headers=auth("sc_bad"))).status_code == 401
    assert (await client.post("/v1/jobs/nope/stop", headers=auth(key))).status_code == 404
    assert (await client.post(f"/v1/jobs/{job_id}/stop", headers=auth(other))).status_code == 403
    first = await client.post(f"/v1/jobs/{job_id}/stop", headers=auth(key))
    second = await client.post(f"/v1/jobs/{job_id}/stop", headers=auth(key))
    assert first.status_code == second.status_code == 200
    assert first.json()["status"] == second.json()["status"] == "stopped"
    reason = conn.execute("SELECT stop_reason FROM jobs WHERE id = %s", (job_id,)).fetchone()[0]
    assert reason == "user_stop"
    finished = conn.execute("SELECT count(*) FROM events WHERE type = 'job_finished'").fetchone()[0]
    assert finished == 1


# events


async def test_events_replay_in_order_and_close_after_settled(client, conn):
    job_id = make_job(conn)
    for i in range(3):
        db.emit_event(conn, job_id, "domain_judged", {"domain": f"d{i}.com"})
    db.emit_event(conn, job_id, "job_settled", {"pages_fetched": 3, "usd_spent": "0.1"})
    response = await client.get(f"/v1/jobs/{job_id}/events")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = parse_sse(response.text)
    assert [f["event"] for f in frames] == ["domain_judged"] * 3 + ["job_settled"]
    ids = [int(f["id"]) for f in frames]
    assert ids == sorted(ids)
    assert json.loads(frames[0]["data"]) == {"domain": "d0.com"}


async def test_events_resume_from_last_event_id(client, conn):
    job_id = make_job(conn)
    for i in range(3):
        db.emit_event(conn, job_id, "domain_judged", {"domain": f"d{i}.com"})
    db.emit_event(conn, job_id, "job_settled", {})
    first = parse_sse((await client.get(f"/v1/jobs/{job_id}/events")).text)
    resumed = await client.get(
        f"/v1/jobs/{job_id}/events", headers={"Last-Event-ID": first[1]["id"]}
    )
    frames = parse_sse(resumed.text)
    assert [json.loads(f["data"]).get("domain") for f in frames] == ["d2.com", None]


async def test_events_resume_from_an_after_query(client, conn):
    job_id = make_job(conn)
    for i in range(3):
        db.emit_event(conn, job_id, "domain_judged", {"domain": f"d{i}.com"})
    db.emit_event(conn, job_id, "job_settled", {})
    first = parse_sse((await client.get(f"/v1/jobs/{job_id}/events")).text)
    resumed = parse_sse((await client.get(f"/v1/jobs/{job_id}/events?after={first[1]['id']}")).text)
    assert [json.loads(f["data"]).get("domain") for f in resumed] == ["d2.com", None]
    # The header wins over the query, as a browser reconnect sends it.
    header_wins = await client.get(
        f"/v1/jobs/{job_id}/events?after={first[2]['id']}", headers={"Last-Event-ID": first[0]["id"]}
    )
    assert [json.loads(f["data"]).get("domain") for f in parse_sse(header_wins.text)] == ["d1.com", "d2.com", None]


@pytest.mark.parametrize("after", ["abc", "-1", "99999999999999999999999"])
async def test_bad_after_query_starts_over(client, conn, after):
    job_id = make_job(conn)
    db.emit_event(conn, job_id, "job_settled", {})
    response = await client.get(f"/v1/jobs/{job_id}/events?after={after}")
    assert response.status_code == 200
    assert [f["event"] for f in parse_sse(response.text)] == ["job_settled"]


async def test_events_ignore_other_jobs_and_bad_cursors(client, conn):
    job_id, other = make_job(conn), make_job(conn, seeds=("https://other.com/",))
    db.emit_event(conn, other, "domain_judged", {"domain": "x.com"})
    db.emit_event(conn, job_id, "job_settled", {})
    response = await client.get(f"/v1/jobs/{job_id}/events", headers={"Last-Event-ID": "junk"})
    assert [f["event"] for f in parse_sse(response.text)] == ["job_settled"]


async def test_events_stream_waits_for_new_events_until_settled(client, conn, monkeypatch):
    monkeypatch.setattr("seedcrawl.api.POLL_SECONDS", 0.02)
    job_id = make_job(conn)

    def later():
        db.emit_event(conn, job_id, "domain_judged", {"domain": "late.com"})
        db.emit_event(conn, job_id, "job_settled", {})

    timer = threading.Timer(0.1, later)
    timer.start()
    response = await client.get(f"/v1/jobs/{job_id}/events")
    timer.join()
    assert [f["event"] for f in parse_sse(response.text)] == ["domain_judged", "job_settled"]


async def test_events_send_keepalive_comments(client, conn, monkeypatch):
    monkeypatch.setattr("seedcrawl.api.POLL_SECONDS", 0.02)
    monkeypatch.setattr("seedcrawl.api.KEEPALIVE_SECONDS", 0.05)
    job_id = make_job(conn)
    timer = threading.Timer(0.3, db.emit_event, (conn, job_id, "job_settled", {}))
    timer.start()
    response = await client.get(f"/v1/jobs/{job_id}/events")
    timer.join()
    assert ": keepalive" in response.text


# health, about, cors


async def test_healthz_ok(client):
    response = await client.get("/healthz")
    assert response.status_code == 200 and response.json() == {"ok": True}


async def test_healthz_503_when_the_database_is_down(settings):
    class BrokenPool:
        def connection(self, **kwargs):
            raise RuntimeError("down")

    app = create_app(settings, BrokenPool())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http:
        assert (await http.get("/healthz")).status_code == 503


async def test_about_page(client):
    response = await client.get("/about")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "robots.txt" in response.text and "seedcrawl" in response.text
    assert "keep the requester's IP address only while the crawl runs" in response.text
    assert chr(0x2014) not in response.text


def preflight(origin: str):
    return {
        "Origin": origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
    }


async def test_cors_preflight_from_an_allowed_origin(client):
    response = await client.options("/v1/discover", headers=preflight(ALLOWED_ORIGIN))
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == ALLOWED_ORIGIN
    assert "POST" in response.headers["access-control-allow-methods"]
    assert "authorization" in response.headers["access-control-allow-headers"].lower()


async def test_cors_preflight_from_another_origin_is_refused(client):
    response = await client.options("/v1/discover", headers=preflight("https://evil.example"))
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


async def test_cors_headers_on_simple_requests(client):
    ok = await client.get("/healthz", headers={"Origin": ALLOWED_ORIGIN})
    other = await client.get("/healthz", headers={"Origin": "https://evil.example"})
    assert ok.headers["access-control-allow-origin"] == ALLOWED_ORIGIN
    assert "access-control-allow-origin" not in other.headers


async def test_empty_cors_origins_allow_nobody(settings, pool):
    app = create_app(settings.model_copy(update={"cors_origins": ""}), pool)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http:
        response = await http.get("/healthz", headers={"Origin": ALLOWED_ORIGIN})
    assert "access-control-allow-origin" not in response.headers


# stream limits and lifetime


async def test_stream_caps_per_job_and_in_total_then_frees_slots(client, app, conn):
    job_id = make_job(conn)
    db.emit_event(conn, job_id, "job_settled", {})
    limiter = app.state.streams
    limiter.per_job[job_id] = limiter.per_job_limit
    refused = await client.get(f"/v1/jobs/{job_id}/events")
    assert refused.status_code == 503 and "Too many" in refused.json()["error"]["message"]
    limiter.per_job.clear()
    limiter.per_job["elsewhere"] = limiter.total_limit
    assert (await client.get(f"/v1/jobs/{job_id}/events")).status_code == 503
    limiter.per_job.clear()
    assert (await client.get(f"/v1/jobs/{job_id}/events")).status_code == 200
    assert sum(limiter.per_job.values()) == 0


async def test_reconnect_past_job_settled_ends_at_once(client, conn):
    job_id = make_job(conn)
    db.emit_event(conn, job_id, "job_settled", {})
    conn.execute("UPDATE jobs SET settled_at = now() WHERE id = %s", (job_id,))
    last = conn.execute("SELECT max(id) FROM events").fetchone()[0]
    response = await client.get(f"/v1/jobs/{job_id}/events", headers={"Last-Event-ID": str(last)})
    assert response.status_code == 200 and response.text == ""


async def test_settled_job_without_a_settled_event_ends_the_stream(client, conn):
    job_id = make_job(conn)
    db.emit_event(conn, job_id, "job_finished", {})
    conn.execute("UPDATE jobs SET settled_at = now() WHERE id = %s", (job_id,))
    response = await client.get(f"/v1/jobs/{job_id}/events")
    assert [f["event"] for f in parse_sse(response.text)] == ["job_finished"]


async def test_stream_ends_at_its_maximum_lifetime(client, conn, monkeypatch):
    monkeypatch.setattr("seedcrawl.api.POLL_SECONDS", 0.01)
    monkeypatch.setattr("seedcrawl.api.MAX_STREAM_SECONDS", 0.1)
    job_id = make_job(conn)
    response = await client.get(f"/v1/jobs/{job_id}/events")
    assert response.status_code == 200


@pytest.mark.parametrize("header", ["99999999999999999999", "-1", "1e3"])
async def test_out_of_range_last_event_id_starts_over(client, conn, header):
    job_id = make_job(conn)
    db.emit_event(conn, job_id, "job_settled", {})
    response = await client.get(f"/v1/jobs/{job_id}/events", headers={"Last-Event-ID": header})
    assert response.status_code == 200
    assert [f["event"] for f in parse_sse(response.text)] == ["job_settled"]


# size limits


async def test_oversized_seed_is_rejected(client, key):
    body = {**BODY, "seeds": ["https://lanternhq.com/" + "a" * 2048]}
    assert (await client.post("/v1/discover", json=body, headers=auth(key))).status_code == 422


async def test_oversized_authorization_is_401(client):
    response = await client.post("/v1/discover", json=BODY, headers=auth("sc_" + "a" * 300))
    assert response.status_code == 401


async def test_declared_oversized_body_is_413(client, key):
    response = await client.post(
        "/v1/discover", content=b"x" * 70_000, headers={**auth(key), "Content-Type": "application/json"}
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"


async def test_streamed_oversized_body_is_413(client, key):
    async def chunks():
        for _ in range(20):
            yield b" " * 4096

    response = await client.post(
        "/v1/discover", content=chunks(), headers={**auth(key), "Content-Type": "application/json"}
    )
    assert response.status_code == 413


# headers and error shape


async def test_responses_are_nosniff_and_about_has_a_csp(client):
    health = await client.get("/healthz")
    about = await client.get("/about")
    missing = await client.get("/v1/jobs/nope")
    for response in (health, about, missing):
        assert response.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'none'" in about.headers["content-security-policy"]


async def test_cors_allows_last_event_id(client):
    headers = {**preflight(ALLOWED_ORIGIN), "Access-Control-Request-Headers": "last-event-id"}
    response = await client.options("/v1/jobs/x/events", headers=headers)
    assert response.status_code == 200


async def test_errors_share_one_shape(client, key):
    missing = (await client.get("/v1/jobs/nope")).json()
    assert missing == {"error": {"code": "not_found", "message": "unknown job"}}
    unauthorized = await client.post("/v1/discover", json=BODY)
    assert unauthorized.json()["error"]["code"] == "unauthorized"
    assert unauthorized.headers["www-authenticate"] == "Bearer"
    invalid = (await client.post("/v1/discover", json={**BODY, "seeds": []}, headers=auth(key))).json()
    assert invalid["error"]["code"] == "validation_error"
    assert invalid["error"]["details"][0]["location"] == ["body", "seeds"]
    rejected = (await client.post("/v1/discover", json={**BODY, "seeds": ["ftp://x.com"]}, headers=auth(key))).json()
    assert rejected["error"]["code"] == "validation_error"
