# Earlier benchmark runs

`v1/` holds my first benchmark runs, made with the code at commit 928defc. They showed a
flaw: in priority order the crawler spent most of its pages on extra pages of sites it had
already judged relevant, so on devtools, the one vertical where the page budget ran out,
plain first-in-first-out order found more relevant domains. The numbers are in
`v1/RESULTS.md`, and the page kinds per run are in each run's `frontier.jsonl`.

I fixed how extra pages are scored, tuning the fix only on a separate vertical
(`bench/results/tuning/`), then ran the reported verticals once more. Those runs are in
`bench/results/` and in `bench/RESULTS.md`. I keep these first runs, with their own
`RESULTS.md`, `results.json` and `curves.png`, so the before and after can both be checked.
I drew no precision sample for them, so their precision folder is empty. They are written by

    uv run python -m bench.report --results-dir bench/archive/v1 --out-dir bench/archive/v1 \
        --precision-dir bench/archive/v1/precision
