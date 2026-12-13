# seedcrawl

seedcrawl is a discovery crawler I built. You give it a few seed sites and one sentence about
what you are looking for, and it returns other sites of that kind that you did not know to
look for. It crawls outward from the seeds, has a small model (Claude Haiku 5.5) judge each new
domain from its home page, and only follows links from domains that fit. I built it to work
through the parts of crawling that are easy to get wrong at small scale and expensive at large
scale: a shared frontier that survives killed workers, politeness across many jobs, a guard
against requests to private addresses, and a priority order that I measure against plain
first-in, first-out order instead of assuming it helps.

![The watch page of a finished devtools benchmark crawl](docs/watch-page.png)

## Try it

<!-- hosted:start (the two hosts below are filled in at deploy) -->
The start page is at https://<pages-host>. It links to a finished example crawl and to the How
it works page. Crawls without an API key are open, within a small page, spend and time budget.

```sh
curl -s https://<api-host>/v1/discover \
  -H 'Content-Type: application/json' \
  -d '{"seeds": ["https://www.python.org/community/", "https://www.djangoproject.com/"],
       "looking_for": "open-source Python web frameworks and libraries with their own project websites",
       "budget": {"pages": 200, "usd": 0.20, "minutes": 10}}'
```
<!-- hosted:end -->

The response has a `job_id` and a `watch_url`. The watch page shows the domain graph, the
discovery curve and every relevant domain with the model's one-line reason. The same data is in
the API: `GET /v1/jobs/{id}`, `GET /v1/jobs/{id}/domains` and a server-sent event stream at
`GET /v1/jobs/{id}/events`. API keys still work (`Authorization: Bearer`); `docs/deploy.md`
shows how to create one.

## How discovery works

1. **Seeds.** I fetch each seed page and read its links.
2. **Candidate domains.** Every link to another site becomes a candidate domain (the registrable
   domain, so subdomains count once), with its anchor text and nearby text kept as evidence. A
   block list drops social networks, CDNs, payment providers, app stores and other platforms.
3. **Score before fetch.** Each candidate's home page goes on the frontier with a priority made
   from how well the anchor and nearby text match terms the model derives from the sentence, the
   judge's confidence in the linking domain, how many relevant domains link to it, and its hop
   distance from a seed. Workers always take the highest one whose host is free.
4. **Judge after fetch.** Cheap rules first: errors, parked domains, pages that are not HTML,
   login walls and near copies of a page already judged cost no model call. Otherwise one forced
   tool call returns relevant or not, a confidence, whether the page lists such sites, and a
   one-line reason. A near-empty home page gets one more page read.
5. **Expand only what fits.** Links are followed only from relevant domains and from pages that
   list such sites, up to a hop limit. Their list-like pages (partners, stockists, directories)
   are queued too, each one ranked lower than the last, so new domains come first. Search
   expansion, finding sites no crawled page links to, is not built; it is the next step, and
   every number below comes from the crawl alone.
6. **Stop** at the page, spend or time budget, or when there is nothing left to follow.

The [How it works page](seedcrawl/static/how.html), linked from the start page, explains each
step with the real settings and drawings.

## Results

I ran each benchmark vertical twice with the same crawler, seeds, judge and budget: once in
priority order and once in first-in, first-out order (`fifo`). A third run on one vertical (`chaos`) kills
worker processes on a timer. The lists of known sites used for recall were written before any
run and are marked DRAFT in `bench/verticals/` until I have checked them; precision cells say
"not checked yet" until I have checked a sample by hand.

<!-- results:start -->
These tables are written by `python -m bench.report` from the raw rows of each run; I do not edit them. Run settings and how every column is defined are in [bench/RESULTS.md](bench/RESULTS.md). My first runs showed a flaw in the priority order; they and the fix are described in [bench/archive/README.md](bench/archive/README.md).

I tuned the rule for extra pages of known domains on a separate vertical (tuning_scisoftware), never on the verticals reported here; its runs and log are in bench/results/tuning/.

### Discovery

No runs yet.

### Chaos

No chaos run yet.
<!-- results:end -->

## Design notes

- **Leases.** The frontier is a Postgres table of URLs. A worker leases one row at a time with a
  fresh random token and a short expiry, and renews it while it fetches and waits on the model.
  Workers keep no state, so any of them can be killed at any moment. A janitor in every worker
  process (one at a time, by advisory lock) returns expired leases to the queue; after a fixed
  number of attempts a URL is marked failed.
- **Fencing.** Every write that claims or finishes work checks the lease token: the page
  reservation before each request, each renewal, giving a URL back, and the result. The result
  is one transaction that marks the row done only where the token still matches, so a late
  worker's links and verdict roll back with it. Writes a retry can repeat are idempotent: URLs
  are unique per crawl, a domain row is inserted once, an inlink counts once per linking domain.
  Model spend is the one write that is not fenced, on purpose: a paid call is charged even when
  its result is dropped.
- **Host politeness.** A lease holds its site (the registrable domain) across every crawl and
  worker, so each site has at most one request in flight, and the next request to it waits out a
  fixed delay. robots.txt is checked before every page and cached per origin; if it answers with
  a server error or cannot be reached, I treat the site as closed. Each crawl caps the URLs it
  queues per domain. The user agent names seedcrawl and links to a page that says how to block it.
- **SSRF guard.** Every request, each redirect hop included, resolves its host once and is
  refused if any address is not a global one (private, loopback, link-local, multicast, reserved,
  or IPv4 inside IPv6). The connection goes to the vetted address with the original name kept
  for TLS, so a second DNS answer cannot move it. Only port 80 for http and 443 for https are
  allowed, and redirects, total time and page size are capped.
- **Budgets.** The page budget is exact: each page is reserved in the same statement that checks
  it. Spend and time are checked after every result, under a daily cap across all crawls.

## Limits and what it does not do

- Redirect hops to another site are not checked against that site's robots.txt, block list or host hold; only the public-address guard applies.
- Repeat-request counts and "pages" cover page fetches only; robots.txt requests and redirect hops are not logged.
- A worker killed between a judge call and its charge loses that call's cost (at most one call per kill); a judge call cancelled mid-flight is not charged; a fenced worker can charge spend for up to one renewal interval after a job settles.
- A lost lease after the judge call means the next lease judges again and both calls are paid (counted as duplicate verdicts in chaos).
- The second page of a domain (the /about fallback) does not count against the per-domain URL cap.
- Sitemaps are skipped, sites that render with JavaScript are read as served HTML, and Crawl-delay is not read.
- Each benchmark cell is a single run; the numbers reproduce from the raw files, not from a re-crawl.
- The judge can be wrong: precision is measured by hand on a random sample.
- Search expansion is not built.
- The test suite resets the public schema of the test database, so it needs a database the test user owns.
- The worker supervisor's restart backoff is untested.

## Run it locally

Prerequisites: Python 3.12 via [uv](https://docs.astral.sh/uv/), Postgres 17 running locally
with its tools on your PATH, and `ANTHROPIC_API_KEY` exported in your shell.

```sh
uv sync
createdb seedcrawl
DATABASE_URL=postgresql:///seedcrawl OPEN_ACCESS=true uv run python -m seedcrawl.serve
```

Then open http://localhost:8000 and start a crawl. The last command applies the schema, then
runs the API and the workers in one process tree. `.env.example` lists every other setting;
copy it to `.env` to keep them in a file. The tests run against `TEST_DATABASE_URL`
(`createdb seedcrawl_test`, then `uv run pytest`). Deploying to Railway is in `docs/deploy.md`.
