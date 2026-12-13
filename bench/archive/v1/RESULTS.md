# Benchmark results

## Discovery

| Vertical | Mode | Run | Pages | Relevant found | At hop 1 | At hop 2+ | Relevant per 1,000 pages | Precision | Recall, all known | Recall, known not on a seed page | $ per relevant | Pages per relevant | Repeat HTTP requests | Wall time | Stopped by |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| coffee | priority | 2026-12-12 | 545 | 80 | 35 | 45 | 146.8 | not sampled | 15/30 (50%) | 3/17 (18%) | $0.0013 | 6.8 | 0 | 1m 19s | frontier_empty |
| coffee | fifo | 2026-12-12 | 559 | 82 | 36 | 46 | 146.7 | not sampled | 16/30 (53%) | 3/17 (18%) | $0.0013 | 6.8 | 0 | 1m 26s | frontier_empty |
| coffee | chaos | 2026-12-12 | 583 | 82 | 36 | 46 | 140.7 | not sampled | 15/30 (50%) | 3/17 (18%) | $0.0012 | 7.1 | 26 | 6m 20s | frontier_empty |
| devtools | priority | 2026-12-12 | 2,000 | 307 | 278 | 29 | 153.5 | not sampled | 19/30 (63%) | 0/4 (0%) | $0.0005 | 6.5 | 0 | 2m 51s | budget_pages |
| devtools | fifo | 2026-12-12 | 2,000 | 516 | 369 | 147 | 258.0 | not sampled | 24/30 (80%) | 0/4 (0%) | $0.0006 | 3.9 | 0 | 4m 16s | budget_pages |
| venues_austin | priority | 2026-12-12 | 332 | 21 | 21 | 0 | 63.3 | not sampled | 11/30 (37%) | 0/15 (0%) | $0.0024 | 15.8 | 0 | 1m 34s | frontier_empty |
| venues_austin | fifo | 2026-12-12 | 319 | 21 | 21 | 0 | 65.8 | not sampled | 11/30 (37%) | 0/15 (0%) | $0.0024 | 15.2 | 0 | 1m 28s | frontier_empty |

- coffee: 13 of 30 known domains (seed domains left out, as in recall) are linked from a seed page.
- devtools: 26 of 30 known domains (seed domains left out, as in recall) are linked from a seed page.
- venues_austin: 15 of 30 known domains (seed domains left out, as in recall) are linked from a seed page.

## Chaos

| Vertical | Worker kills | Lost URLs | Judged errors | Failed after repeated kills | Cancelled after the stop | Duplicate committed fetches | Duplicate verdicts | Repeat HTTP requests |
|---|---|---|---|---|---|---|---|---|
| coffee | 19 | 0 | 0 | 0 | 0 | 0 | 0 | 26 |

## Run settings

| Vertical | Mode | Git commit | Uncommitted changes | Budget (pages / $ / minutes) | Chaos interval | Worker processes | Lease loops each | Judge model |
|---|---|---|---|---|---|---|---|---|
| coffee | priority | 928defc5a21c4116ff084d96b39b3fe3f047af61 | no | 2,000 / $2 / 30 | n/a | 2 | 8 | claude-haiku-5-5 |
| coffee | fifo | 928defc5a21c4116ff084d96b39b3fe3f047af61 | no | 2,000 / $2 / 30 | n/a | 2 | 8 | claude-haiku-5-5 |
| coffee | chaos | 928defc5a21c4116ff084d96b39b3fe3f047af61 | no | 2,000 / $2 / 30 | 20s | 2 | 8 | claude-haiku-5-5 |
| devtools | priority | 928defc5a21c4116ff084d96b39b3fe3f047af61 | no | 2,000 / $2 / 30 | n/a | 2 | 8 | claude-haiku-5-5 |
| devtools | fifo | 928defc5a21c4116ff084d96b39b3fe3f047af61 | no | 2,000 / $2 / 30 | n/a | 2 | 8 | claude-haiku-5-5 |
| venues_austin | priority | 928defc5a21c4116ff084d96b39b3fe3f047af61 | no | 2,000 / $2 / 30 | n/a | 2 | 8 | claude-haiku-5-5 |
| venues_austin | fifo | 928defc5a21c4116ff084d96b39b3fe3f047af61 | no | 2,000 / $2 / 30 | n/a | 2 | 8 | claude-haiku-5-5 |

![Relevant domains found against pages fetched](curves.png)

## How I made these numbers

- I run each benchmark as one job, created by `bench/run.py` and crawled by
  `python -m seedcrawl.worker` on a local Postgres. The raw rows of every run are in
  `bench/results/<date>/<vertical>-<mode>/`. `bench/report.py` writes this file from those
  rows; I do not edit it by hand.
- `fifo` is the same crawler with the same judge, block list, caps and "only relevant domains
  expand" rule; the only difference is first-in-first-out frontier order instead of priority.
  `chaos` is a priority job run while the worker supervisor SIGKILLs a random worker process
  at a fixed interval.
- Relevant found counts domains the crawl discovered and the judge marked relevant. Seed
  domains never count. Hop 1 domains were linked from a seed domain's pages; hop 2+ domains
  were reached through other discovered domains. Pages and spend are the job's totals once it
  settled, so work still in flight when the job stopped is included. A job marked "not
  settled" was dumped before that.
- I check precision by hand on the live site, on a random sample (seed 42) of
  relevant domains from the priority run, and report it as checked, with n. Sites I could not
  read are left out. "not checked yet" means a sample is drawn but no answers are filled in,
  "not sampled" means I drew no sample for that run (I sample priority runs only), and
  "sample from another run" means the sample belongs to an older run.
- Recall is the share of a hand-made list of known relevant domains (`known:` in
  `bench/verticals/<vertical>.yaml`) that the crawl found and judged relevant. Known domains
  that are seed domains are left out. The second recall column also leaves out every known
  domain a seed page links to, as recorded once per vertical by `bench/seed_links.py` in
  `bench/verticals/<vertical>.seed_links.json`, so it shows what the crawl found beyond its
  seeds. Both denominators are the same for every run of a vertical.
- Pages counts page fetches only, so it undercounts HTTP requests: robots.txt requests and
  redirect hops are not in it. Wall time runs from the job's start to the moment it stopped;
  it leaves out the settle tail while in-flight leases finish, which pages and spend include.
- Each cell is a single run, so I have no variance to show. Some seeds, such as news front
  pages, change daily: the numbers reproduce from the raw files, not from a re-crawl. The
  search terms are generated by the model for each run and recorded in job.json as `terms`.
- Repeat HTTP requests are page requests beyond the first for each URL. They cover page
  fetches only; robots.txt requests and redirect hops are not logged.
- Chaos: every frontier row that was leased at least once and did not end `done` is in
  exactly one column. Cancelled after the stop: the job had already stopped. Failed after
  repeated kills: reaped until the attempt limit. Judged errors: a homepage that kept failing,
  whose domain got an error verdict. Lost URLs: all the others, including rows left queued in
  a stopped job. Duplicate committed fetches are URLs whose fetch was committed by more than
  one lease; duplicate verdicts are domains with more than one verdict event. Leases cannot
  rule out repeat requests after a worker is killed or stalls, so I count them rather than
  claim zero.
