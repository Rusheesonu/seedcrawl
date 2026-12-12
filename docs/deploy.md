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
     --set 'ANTHROPIC_API_KEY=<your key>' \
     --set 'DAILY_USD_CAP=<usd per day>' \
     --set 'PUBLIC_BASE_URL=https://<your-app>.up.railway.app' \
     --set 'WATCH_BASE_URL=<where the watch page is hosted, optional>' \
     --set 'CORS_ORIGINS=<comma separated origins that call the API>'
   ```

   Generate the public domain first (`railway domain`) so you know
   `PUBLIC_BASE_URL`. The user agent the crawler sends is built from it.

5. Deploy from the local checkout.

   ```
   railway up
   ```

6. Create API keys. The key is printed once, so copy it when it appears.

   ```
   railway run python -m seedcrawl.keys create --name <name>
   ```

   `railway run` executes on your machine, so it needs the database's public
   URL. If it cannot connect, run it inside the container instead with
   `railway ssh` and the same command.

7. Check it.

   ```
   curl https://<your-app>.up.railway.app/healthz
   ```

   It returns `{"ok":true}` with status 200 when the API can reach Postgres.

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
