# Deploying seedcrawl on Railway

One service runs the API and the workers in a single container
(`python -m seedcrawl.serve`), next to Railway's managed Postgres. The
defaults are 2 worker processes with 4 lease loops each, which fits the 1 GB
limit on the trial plan. Override with the `WORKERS` and `CONCURRENCY`
variables. Hosts that prefer separate processes can use the `Procfile`
(`web` and `worker`) instead.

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

4. Set the variables on the app service. Values are placeholders; set the
   real ones yourself.

   ```
   railway variables \
     --set 'DATABASE_URL=${{Postgres.DATABASE_URL}}' \
     --set 'RAILWAY_DEPLOYMENT_DRAINING_SECONDS=45' \
     --set 'DAILY_USD_CAP=<usd per day>' \
     --set 'PUBLIC_BASE_URL=https://<your-app>.up.railway.app' \
     --set 'WATCH_BASE_URL=<where the watch page is hosted, optional>' \
     --set 'CORS_ORIGINS=<comma separated origins that call the API>'
   ```

   Set `ANTHROPIC_API_KEY` in the dashboard (the service's Variables tab), so
   it stays out of your shell history. The container exits with status 2 and a
   clear message in the logs if it or `DATABASE_URL` is missing, so a missing
   variable shows up as a failed deploy.

   Generate the public domain first (`railway domain`) so you know
   `PUBLIC_BASE_URL`. The user agent the crawler sends is built from it.

5. Deploy from the local checkout.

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
