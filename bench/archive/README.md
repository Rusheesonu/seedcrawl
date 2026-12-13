# Earlier benchmark runs

`v1/` holds my first benchmark runs, made with the code at commit 928defc. They showed a
flaw: in priority order the crawler spent most of its pages on extra pages of sites it had
already judged relevant (1,428 of 2,000 pages on devtools), so plain first-in-first-out order
found more relevant domains (516 against 307 at 2,000 pages).

I fixed how extra pages are scored, tuning the fix only on a separate vertical
(`bench/results/tuning/`), then ran the reported verticals once more. Those runs are in
`bench/results/` and in `bench/RESULTS.md`. I keep these first runs, with their own
`RESULTS.md` written by `python -m bench.report --results-dir bench/archive/v1 --out-dir bench/archive/v1`,
so the before and after can both be checked.
