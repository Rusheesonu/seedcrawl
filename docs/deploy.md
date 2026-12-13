# Deploying seedcrawl on Railway

One service runs the API and the workers in a single container
(`python -m seedcrawl.serve`), next to Railway's managed Postgres. The
defaults are 2 worker processes with 4 lease loops each, which fits the 1 GB
limit on the trial plan. Override with the `WORKERS` and `CONCURRENCY`
variables. The start page and the How it works page can also be published as
a static site on GitHub Pages that calls the API cross-origin (step 8).

## Steps

1. Install the CLI and log in.

   ```
   brew install railway
   railway login
   ```

2. From the repo root, create a project and link it.

   ```
   railway init --name seedcrawl
   ```

3. Add Postgres from the dashboard (New, Database, PostgreSQL), then add an
   empty service for the app and link to it.

   ```
   railway service
   ```

4. Set the variables on the app service. Values in angle brackets are
   placeholders; the others are the values I suggest.

   ```
   railway variables \
     --set 'DATABASE_URL=${{Postgres.DATABASE_URL}}' \
     --set 'RAILWAY_DEPLOYMENT_DRAINING_SECONDS=45' \
     --set 'PUBLIC_BASE_URL=https://<your-app>.up.railway.app' \
     --set 'README_URL=https://github.com/<you>/seedcrawl#readme' \
     --set 'CORS_ORIGINS=https://<you>.github.io' \
     --set 'WATCH_BASE_URL=https://<you>.github.io/seedcrawl' \
     --set 'DAILY_USD_CAP=5.00' \
     --set 'OPEN_ACCESS=true' \
     --set 'TRUST_PROXY_HEADERS=true' \
     --set 'OPEN_MAX_RUNNING_JOBS=2' \
     --set 'OPEN_MAX_PAGES=300' \
     --set 'OPEN_MAX_USD=0.25' \
     --set 'OPEN_MAX_MINUTES=10' \
     --set 'OPEN_DAILY_USD_CAP=2.00'
   ```

   - `PUBLIC_BASE_URL` is the app's public domain. Generate it first
     (`railway domain`). The crawler's user agent links its /about page.
   - `README_URL` is where /about, the start page and the user agent send
     people who want to report a problem.
   - `CORS_ORIGINS` is the origin of the GitHub Pages site (scheme and host,
     no path), so its pages can call the API.
   - `WATCH_BASE_URL` is where the API's `watch_url` points: the Pages site,
     path included. Leave it out to serve the watch page from the API.
   - `DAILY_USD_CAP` caps model spend across all crawls each UTC day.
   - `OPEN_ACCESS` lets anyone start a crawl without a key, one per client
     address, within the `OPEN_MAX_*` budget, and `OPEN_DAILY_USD_CAP` for all
     keyless crawls each day.
   - `TRUST_PROXY_HEADERS` takes the client address from `X-Real-IP`, which
     Railway's edge sets. Step 9 checks that the edge overwrites a value the
     client sends, and says what to do if it does not.
   - `EXAMPLE_JOB` is set later, in step 8, once a finished crawl exists.

   Set `ANTHROPIC_API_KEY` in the dashboard (the service's Variables tab), so
   it stays out of your shell history. The container exits with status 2 and a
   clear message in the logs if it or `DATABASE_URL` is missing, so a missing
   variable shows up as a failed deploy.

5. Deploy. `railway up` uploads the directory it runs in, so run it from a
   clean clone of the repository.

   ```
   railway up
   ```

6. Create API keys. The key is printed once, so copy it when it appears.
   `railway run` would run on your machine, where the private database host
   does not resolve, so open a shell inside the app service instead.

   ```
   railway ssh
   python -m seedcrawl.keys create --name <name>
   ```

   Or run it locally against the database's public URL (copy
   `DATABASE_PUBLIC_URL` from the Postgres service's Variables tab):

   ```
   DATABASE_URL=<DATABASE_PUBLIC_URL> uv run python -m seedcrawl.keys create --name <name>
   ```

7. Check it.

   ```
   curl https://<your-app>.up.railway.app/healthz
   ```

   It returns `{"ok":true}` with status 200 when the API can reach Postgres.

8. Publish the start page on GitHub Pages. Start one crawl to show as the
   example, wait until it finishes, and set its id on the app service:

   ```
   railway variables --set 'EXAMPLE_JOB=<job id>'
   ```

   Then build the static site. `--open` shows the keyless limits on the start
   page and reads them from the `OPEN_MAX_*` variables in your shell, so
   export the same values as on the app service if you changed any defaults.
   The output directory is ignored by git.

   ```
   uv run python scripts/build_pages.py \
     --api https://<your-app>.up.railway.app \
     --open \
     --example-job <job id> \
     --readme https://github.com/<you>/seedcrawl#readme \
     --out site
   ```

   Publish `site/` as the `gh-pages` branch of the GitHub repository:

   ```
   cd site
   git init -b gh-pages
   git add -A
   git commit -m "Pages build"
   git push --force https://github.com/<you>/seedcrawl.git gh-pages
   ```

   In the repository's Settings, Pages, choose "Deploy from a branch",
   `gh-pages`, folder `/ (root)`. The site is then at
   `https://<you>.github.io/seedcrawl/`; its origin, `https://<you>.github.io`,
   is the `CORS_ORIGINS` value from step 4. Rebuild and push again whenever
   the API URL, the example job or the static files change.

9. Check that clients cannot pick their own address. With
   `TRUST_PROXY_HEADERS=true`, the per-address limit on keyless crawls is only
   as good as Railway's edge overwriting the `X-Real-IP` header a client
   sends. From one machine, while no other keyless crawl is running, start two
   small keyless crawls right after each other with different forged values:

   ```
   for ip in 9.9.9.9 8.8.8.8; do
     curl -s -w ' %{http_code}\n' https://<your-app>.up.railway.app/v1/discover \
       -H 'Content-Type: application/json' -H "X-Real-IP: $ip" \
       -d '{"seeds": ["https://www.python.org/"], "looking_for": "Python web frameworks",
            "budget": {"pages": 5, "usd": 0.01, "minutes": 1}}'
   done
   ```

   The first answers 201. If the edge overwrites the header, both requests
   come from your real address and the second answers 429 with "You already
   have an open crawl running". If the second answers 201, the edge passed
   your forged value through: set `TRUST_PROXY_HEADERS=false`. The app then
   keys clients by the address that connects to it, which is Railway's proxy,
   so keyless crawls share the proxy's addresses and the per-address limit
   applies to them together rather than to each person. Run the check again
   after changing it.

## Restarts and deploys

On a deploy or restart Railway sends SIGTERM and waits before SIGKILL. The
workers need up to about 45 seconds to finish and hand back their leases, so
the variables step above sets `RAILWAY_DEPLOYMENT_DRAINING_SECONDS=45` on the app service. If a
container is killed anyway, the leases it held are reaped and retried by the
janitor, so no work is lost.

## Logs

```
railway logs
```

## Stopping it to save credit

The trial bills by actual usage, so stop what you are not using.

```
railway down
```

removes the latest deployment of the app. Leaving Postgres running costs a
little; the data stays. Run `railway up` again to bring the app back. To drop
the project completely, delete it from the dashboard.

## Cost

Idle cost is small because the app does nothing without jobs, but the
container and the database both bill for memory and CPU while they run. My
estimate is well under a dollar a day at idle. Check the Railway usage page
for the real number.
