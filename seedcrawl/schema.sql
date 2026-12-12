CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS api_keys (
    id          serial PRIMARY KEY,
    name        text,
    key_hash    text UNIQUE,
    created_at  timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS jobs (
    id              text PRIMARY KEY,
    api_key_id      int REFERENCES api_keys (id),
    looking_for     text,
    terms           jsonb,
    seeds           jsonb,
    mode            text CHECK (mode IN ('priority', 'fifo')),
    expand_search   bool,
    budget_pages    int,
    budget_usd      numeric(10, 4),
    budget_minutes  int,
    status          text CHECK (status IN ('queued', 'running', 'done', 'stopped', 'failed')),
    stop_reason     text,
    pages_fetched   int DEFAULT 0,
    usd_spent       numeric(10, 6) DEFAULT 0,
    created_at      timestamptz DEFAULT now(),
    started_at      timestamptz,
    finished_at     timestamptz
);

CREATE TABLE IF NOT EXISTS domains (
    job_id             text REFERENCES jobs (id) ON DELETE CASCADE,
    domain             text,
    status             text CHECK (status IN (
                           'candidate', 'judging', 'relevant', 'irrelevant',
                           'blocked', 'unreadable', 'error')),
    priority           float,
    hops               int,
    found_from         text,
    evidence           text,
    inlinks_relevant   int DEFAULT 0,
    confidence         float,
    is_list            bool DEFAULT false,
    reason             text,
    first_seen         timestamptz DEFAULT now(),
    judged_at          timestamptz,
    PRIMARY KEY (job_id, domain)
);

CREATE TABLE IF NOT EXISTS frontier (
    id                bigserial PRIMARY KEY,
    job_id            text REFERENCES jobs (id) ON DELETE CASCADE,
    url               text,
    domain            text,
    kind              text CHECK (kind IN ('seed', 'home', 'expand')),
    priority          float,
    seq               bigserial,
    state             text CHECK (state IN ('queued', 'leased', 'done', 'failed')),
    lease_token       uuid,
    lease_expires_at  timestamptz,
    worker_id         text,
    attempts          int DEFAULT 0,
    UNIQUE (job_id, url)
);

CREATE INDEX IF NOT EXISTS frontier_dequeue_idx
    ON frontier (state, priority DESC, seq);

CREATE TABLE IF NOT EXISTS host_clock (
    host              text PRIMARY KEY,
    next_allowed_at   timestamptz
);

CREATE TABLE IF NOT EXISTS fetch_log (
    id            bigserial PRIMARY KEY,
    job_id        text REFERENCES jobs (id) ON DELETE CASCADE,
    url           text,
    worker_id     text,
    lease_token   uuid,
    started_at    timestamptz,
    status_code   int,
    committed     bool DEFAULT false
);

CREATE TABLE IF NOT EXISTS events (
    id       bigserial PRIMARY KEY,
    job_id   text REFERENCES jobs (id) ON DELETE CASCADE,
    type     text,
    payload  jsonb,
    at       timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS spend_daily (
    day  date PRIMARY KEY,
    usd  numeric(10, 6)
);
