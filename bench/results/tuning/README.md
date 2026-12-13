# Tuning log: extra pages of known domains

The rule that scores extra pages of known domains (seedcrawl/priority.py
`expand_priority`, seedcrawl/crawl.py `_enqueue_peers`) was tuned on the
held-out vertical `tuning_scisoftware` only (bench/verticals/tuning_scisoftware.yaml,
`tuning_set: true`). No run of the reported verticals was read while tuning.
Runs here sit outside the dated folders, so bench/report.py never reports them.

## Pre-registration (as written before the first tuning run)

Tuning vertical: `bench/verticals/tuning_scisoftware.yaml` (open-source scientific
software projects; `tuning_set: true`; 5 server-rendered seeds checked with
`bench/seed_links.py`: 103, 75, 15, 32 and 59 outbound domains; two other
candidates returned 0 and 5 domains and were dropped). No run of coffee,
venues_austin or devtools is read or used.

Hypothesis. Expand rows (extra list-like pages of a domain already judged
relevant) are scored with a full anchor match (PEER_PAGE_MATCH = 1.0) plus the
domain's own confidence, so every relevant domain contributes up to 24 rows that
outrank almost every unjudged home (whose anchor match is usually low). Extra
pages of a known site mostly link to domains already claimed, so discovery
starves. If later extra pages of a domain are scored lower, homes win the
frontier and relevant domains are found faster.

Change (iteration 1). An expand row's priority is the current peer score
divided by the number of that domain's URLs already in the frontier when it is
queued (home included), so the first extra page of a domain gets 1/2, the next
1/3, and so on. Domains the judge marked as lists are exempt (they keep the
full score), because a directory's extra pages are exactly where new domains
are. FIFO is untouched (enqueue still stores 0).

Success criterion, on tuning_scisoftware, 2,000 pages, one run each:
1. priority finds at least as many relevant domains (status relevant, hops >= 1)
   as FIFO at 2,000 pages, and
2. priority finds more than FIFO at 500 pages.
Supporting check (not a pass/fail gate): priority's share of fetches on expand
rows falls below the baseline priority run's share.

Procedure. One baseline pair (current code, priority and FIFO) to confirm the
flaw reproduces on the tuning vertical; this is a measurement, not a tuning
iteration. Then at most 3 tuning iterations, each one priority run on changed
code compared with the same baseline FIFO run (FIFO code does not change).
Every iteration is recorded below, pass or fail.

Amendment, made while the baseline runs were in progress and before any
changed code ran: the sentence above ("divided by the number of URLs already
in the frontier") contradicts its own 1/2, 1/3 example. Clarified as: the
divisor is the page's own position among the domain's URLs, that is 1 + URLs
already queued.

## Runs

Relevant = domains with status relevant and hops >= 1. Pages by kind come from
fetch_log joined to the frontier row of each lease (a home lease can fetch a
second page, counted as home). Curve points are the job's own curve events.
All runs: `--pages 2000 --usd 2 --minutes 30`, database seedcrawl_bench_tune,
every run stopped on its page budget.

| run | folder | code commit | pages (seed/home/expand) | @250 | @500 | @1000 | @2000 | usd |
|---|---|---|---|---|---|---|---|---|
| baseline FIFO | baseline/ | 89f066c | 5 / 1756 / 239 | 98 | 148 | 218 | 327 | 0.29 |
| baseline priority | baseline/ | 89f066c | 5 / 1452 / 543 | 71 | 126 | 233 | 383 | 0.25 |
| iteration 1 priority | iter1/ | 133b8c8 | 5 / 1769 / 226 | 74 | 141 | 212 | 339 | 0.28 |
| iteration 2, void | iter2-void-api503/ | ccd7ef0 | 0 pages | | | | | 0.00 |
| iteration 2 priority | iter2/ | ccd7ef0 (recorded at a7bf89b) | 5 / 1947 / 48 | 91 | 165 | 256 | 360 | 0.32 |

Baseline. The flaw reproduces in its early form: priority spent 543 pages (27%)
on expand rows against FIFO's 239 (12%) and trailed FIFO at 250 and 500 pages.
By 2,000 pages it was ahead (383 vs 327). Against the criterion the baseline
fails (126 < 148 at 500).

Iteration 1 (divide by position, lists exempt). Criterion 1 met (340 settled
>= 327), criterion 2 not met (141 < 148). FAIL. Diagnosis, from the tuning runs
only:
- In its first 500 fetches iteration 1 still spent 78 on expand rows (FIFO 30).
  Their priorities were 0.29 to 0.35 (first extra page at half) and 0.61 to
  0.66 (exempt list domains), while queued homes sat mostly at 0.2 to 0.3.
- Relevant domains found per fetched page, by kind, across the three runs so
  far: expand pages of list domains found 0 relevant domains in every run (66,
  64 and 27 pages); expand pages of other domains 0.07 to 0.20; a home fetch is
  itself a judgement (about 0.19 relevant per home) plus about 0.07 via links.
  The list exemption had no support.

Iteration 2 (pre-registered after iteration 1, same criterion): extra pages get
no anchor credit (PEER_PAGE_MATCH 1.0 to 0.0) and the list exemption is
removed, keeping the division by position. The first attempt is void: the API
answered 503 ("credential validation failed") at term expansion and the job
failed with 0 pages and $0; its dump is kept. The rerun on unchanged code met
both criteria (360 >= 327 at 2,000; 165 > 148 at 500). It is still a little
behind FIFO at 250 pages (91 vs 98). Iteration 3 was not used.

## Noise

One run per arm. Hops-1 domains came out 112, 151, 112 and 112 relevant (in the
baseline priority run 150 of the 151 were linked from seed pages) across runs, moved by fetch errors (60, 18, 59
and 58 errors among hops-1 homes in the first 500 fetches of FIFO, baseline
priority, iteration 1 and iteration 2). Gaps of a few dozen at 2,000 pages are
within that noise: baseline priority (383) finished above iteration 2 (360).

## Verdict

Criterion met, within the one-run noise measured here. The robust effect is
the shift of pages from extra pages of known domains to new home pages: expand
fetches fell from 543 (baseline priority) to 48, homes rose from 1,452 to 1,947.

## Timeline

From commit times and each run's run.json (UTC):
- 22:27:20 vertical committed (89f066c); 22:27:39 baseline priority run
  started, 19 s later. The pre-registration was written in that gap, in a file
  outside the repo, so the repo cannot show it predates the run.
- 22:46:02 iteration 1 run ended; 22:47:37 iteration 2 code committed
  (ccd7ef0), about 96 s later. Iteration 2's diagnosis and code were written
  within that window, so their order relative to the data cannot be shown from
  the repo; this log is the only record.
- 22:47:38 void attempt; 22:48:15 to 22:54:14 iteration 2 run.
