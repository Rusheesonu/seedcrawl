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

<!-- hosted:start -->
The start page is at https://rusheesonu.github.io/seedcrawl. It links to a finished example
crawl and to the How it works page at https://rusheesonu.github.io/seedcrawl/how. Crawls
without an API key are open, within a small page, spend and time budget.

```sh
curl -s https://app-production-a708ba5e.up.railway.app/v1/discover \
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

The How it works page (served at `/how`, source in `seedcrawl/static/how.html`), linked from the
start page, explains each step with the real settings and drawings.

## Results

I ran each benchmark vertical twice with the same crawler, seeds, judge and budget: once in
priority order and once in first-in, first-out order (`fifo`). A third run on one vertical (`chaos`) kills
worker processes on a timer. I wrote the lists of known sites used for recall (`known:` in
`bench/verticals/`) before any run. The precision check is still pending: I have drawn a random
sample of each priority run's relevant domains (`bench/precision/`) but not yet checked it by
hand, so for now the precision cells say "not checked yet" or "not sampled".

I found a flaw in the priority order on my first devtools run, which is a reported vertical. I
tuned the fix only on a separate vertical (tuning_scisoftware), then ran each reported vertical
once more; the tables below show those reruns.

<!-- results:start -->
These tables are written by `python -m bench.report` from the raw rows of each run; I do not edit them. Run settings and how every column is defined are in [bench/RESULTS.md](bench/RESULTS.md). My first runs showed a flaw in the priority order; they and the fix are described in [bench/archive/README.md](bench/archive/README.md).

I tuned the rule for extra pages of known domains on a separate vertical (tuning_scisoftware), never on the verticals reported here; its runs and log are in bench/results/tuning/.

### Discovery

| Vertical | Mode | Run | Pages | Relevant found | At hop 1 | At hop 2+ | Relevant per 1,000 pages | Precision | Recall, all known | Recall, known not on a seed page | $ per relevant | Pages per relevant | Repeat HTTP requests | Wall time | Stopped by |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| coffee | priority | 2026-12-13 | 558 | 81 | 36 | 45 | 145.2 | not checked yet | 15/30 (50%) | 3/17 (18%) | $0.0013 | 6.9 | 0 | 1m 49s | frontier_empty |
| coffee | fifo | 2026-12-13 | 560 | 82 | 37 | 45 | 146.4 | not sampled | 16/30 (53%) | 3/17 (18%) | $0.0013 | 6.8 | 0 | 1m 31s | frontier_empty |
| coffee | chaos | 2026-12-13 | 575 | 80 | 35 | 45 | 139.1 | not sampled | 15/30 (50%) | 3/17 (18%) | $0.0013 | 7.2 | 19 | 5m 44s | frontier_empty |
| devtools | priority | 2026-12-13 | 2,000 | 618 | 366 | 252 | 309.0 | not checked yet | 24/30 (80%) | 0/4 (0%) | $0.0006 | 3.2 | 0 | 5m 28s | budget_pages |
| devtools | fifo | 2026-12-13 | 2,000 | 520 | 367 | 153 | 260.0 | not sampled | 24/30 (80%) | 0/4 (0%) | $0.0006 | 3.8 | 0 | 4m 00s | budget_pages |
| venues_austin | priority | 2026-12-13 | 337 | 20 | 20 | 0 | 59.3 | not checked yet | 11/30 (37%) | 0/15 (0%) | $0.0026 | 16.9 | 0 | 1m 58s | frontier_empty |
| venues_austin | fifo | 2026-12-13 | 324 | 20 | 20 | 0 | 61.7 | not sampled | 11/30 (37%) | 0/15 (0%) | $0.0026 | 16.2 | 0 | 1m 26s | frontier_empty |

- coffee: 13 of 30 known domains (seed domains left out, as in recall) are linked from a seed page.
- devtools: 26 of 30 known domains (seed domains left out, as in recall) are linked from a seed page.
- venues_austin: 15 of 30 known domains (seed domains left out, as in recall) are linked from a seed page.

- coffee: both orders ran out of links to follow before the page budget, so both end near the same total (priority 81 relevant in 558 pages, fifo 82 in 560). Only how early they are found differs: by page 279, priority had 20 and fifo 28.
- venues_austin: both orders ran out of links to follow before the page budget, so both end near the same total (priority 20 relevant in 337 pages, fifo 20 in 324). Only how early they are found differs: by page 162, priority had 19 and fifo 20.

![Relevant domains found against pages fetched](bench/curves.png)

### Chaos

| Vertical | Worker kills | Lost URLs | Judged errors | Failed after repeated kills | Cancelled after the stop | Duplicate committed fetches | Duplicate verdicts | Repeat HTTP requests |
|---|---|---|---|---|---|---|---|---|
| coffee | 17 | 0 | 0 | 0 | 0 | 0 | 0 | 19 |

Chaos columns: every frontier row that was leased at least once and did not end `done` is in
  exactly one column. Cancelled after the stop: the job had already stopped. Failed after
  repeated kills: reaped until the attempt limit. Judged errors: a homepage that kept failing,
  whose domain got an error verdict. Lost URLs: all the others, including rows left queued in
  a stopped job. Duplicate committed fetches are URLs whose fetch was committed by more than
  one lease; duplicate verdicts are domains with more than one verdict event. Leases cannot
  rule out repeat requests after a worker is killed or stalls, so I count them rather than
  claim zero.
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
  queues per domain. The user agent names seedcrawl and links to the API's /about page, which
  says how to block it and where to report a problem; without a public address it links to
  `README_URL`, or to nothing.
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
- A lost lease after the judge call means the next lease judges the domain again and both calls are paid. The fenced lease's result rolls back, so only one verdict is recorded and the extra call appears in no count; only its repeated homepage fetch shows, in repeat HTTP requests.
- The second page of a domain (the /about fallback) does not count against the per-domain URL cap.
- Sitemaps are skipped, sites that render with JavaScript are read as served HTML, and Crawl-delay is not read.
- Each benchmark cell is a single run; the numbers reproduce from the raw files, not from a re-crawl.
- The judge can be wrong. I measure precision by hand on a random sample, and that check is still pending.
- The cheap rules do not check the page's language, so a page in another language goes to the judge.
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
