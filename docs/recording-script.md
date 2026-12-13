# Recording script

A 75-second screen recording of the hosted start page and watch page, browser at 1440 by 900,
light theme, one take with the crawl sped up in the middle. What I say is in quotes; what is on
screen is below it. I read every number off the screen as it is, so nothing here needs updating
when the results change.

Before recording: open the start page in one tab and `bench/curves.png` (or the benchmark section
of the How it works page) in a second tab. Have the devtools seeds and sentence from
`bench/verticals/devtools.yaml` in the clipboard, seeds one per line.

## 0:00 to 0:10, the idea

"This is seedcrawl, a discovery crawler I built. I give it a few sites and one sentence, and it
finds other sites of that kind that I did not know to look for."

On screen: the start page, with the example filled in. Click "Clear the example".

## 0:10 to 0:20, paste seeds

"I'm looking for companies that sell developer tools. My seeds are an awesome list, a few
conference sponsor pages and a newsletter issue."

On screen: paste the seeds, then the sentence. Leave the budget as it is. Click "Start the crawl".

## 0:20 to 0:40, the graph grows

"Each square is a seed. Each new dot is a domain the crawl found and the model judged from its
home page: darker is surer, larger has more relevant sites linking to it. It only follows links
from sites that fit, so the crawl stays on topic."

On screen: the watch page. Let the domain map fill in; the newest find is ringed. Speed this part
up and show a small "sped up" label while it is. Point at the counters: pages, new relevant
domains, model spend.

## 0:40 to 1:00, three finds and their reasons

"Here is what it found. Every domain comes with the model's one-line reason and the page that
led to it."

On screen: in the Relevant domains table, hover three rows one after another. For each, read the
domain, the "Why it fits" reason and "Found from". Open the third domain in a new tab for two
seconds to show it is a real company of that kind, then come back.

## 1:00 to 1:15, the curve against FIFO

"The frontier fetches the most promising link first. To check that this helps, I run the same
crawler in plain first-in, first-out order. This is the discovery curve for both, from the
benchmark runs in the repo. Every number there is written by a script from the raw rows."

On screen: switch to the curves tab. Trace the priority line against the fifo line for the
devtools panel with the cursor. End on the README results table for a second.

## Checks before publishing

- The clip is 75 seconds or shorter.
- The sped-up part is labelled.
- No API key, `.env` or terminal with secrets is visible at any point.
