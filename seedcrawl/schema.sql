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
    looking_for     text NOT NULL,
    terms           jsonb,
    seeds           jsonb NOT NULL,
    mode            text NOT NULL CHECK (mode IN ('priority', 'fifo')),
    expand_search   bool,
    budget_pages    int NOT NULL,
    budget_usd      numeric(10, 4) NOT NULL,
    budget_minutes  int NOT NULL,
    status          text NOT NULL CHECK (status IN ('queued', 'running', 'done', 'stopped', 'failed')),
    stop_reason     text,
    pages_fetched   int DEFAULT 0,
    usd_spent       numeric(10, 6) DEFAULT 0,
    created_at      timestamptz DEFAULT now(),
    started_at      timestamptz,
    finished_at     timestamptz,
    settled_at      timestamptz,
    -- Set for jobs started without a key under open access.
    client_ip       text
);

ALTER TABLE jobs ADD COLUMN IF NOT EXISTS client_ip text;

CREATE TABLE IF NOT EXISTS domains (
    job_id             text NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    domain             text,
    status             text NOT NULL CHECK (status IN (
                           'candidate', 'judging', 'relevant', 'irrelevant',
                           'blocked', 'unreadable', 'error')),
    priority           float,
    hops               int NOT NULL,
    found_from         text,
    evidence           text,
    inlinks_relevant   int DEFAULT 0,
    confidence         float,
    is_list            bool DEFAULT false,
    reason             text,
    simhash            bigint,
    first_seen         timestamptz DEFAULT now(),
    judged_at          timestamptz,
    PRIMARY KEY (job_id, domain)
);

CREATE TABLE IF NOT EXISTS frontier (
    id                bigserial PRIMARY KEY,
    job_id            text NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    url               text NOT NULL,
    domain            text NOT NULL,
    kind              text NOT NULL CHECK (kind IN ('seed', 'home', 'expand')),
    priority          float NOT NULL,
    seq               bigserial,
    state             text NOT NULL CHECK (state IN ('queued', 'leased', 'done', 'failed', 'cancelled')),
    lease_token       uuid,
    lease_expires_at  timestamptz,
    worker_id         text,
    attempts          int DEFAULT 0,
    UNIQUE (job_id, url)
);

CREATE INDEX IF NOT EXISTS frontier_dequeue_idx
    ON frontier (state, priority DESC, seq);

CREATE INDEX IF NOT EXISTS frontier_job_domain_idx
    ON frontier (job_id, domain);

CREATE TABLE IF NOT EXISTS host_clock (
    host              text PRIMARY KEY,
    next_allowed_at   timestamptz,
    holder            uuid
);

CREATE TABLE IF NOT EXISTS fetch_log (
    id            bigserial PRIMARY KEY,
    job_id        text NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    url           text NOT NULL,
    worker_id     text,
    lease_token   uuid,
    started_at    timestamptz,
    status_code   int,
    committed     bool DEFAULT false
);

CREATE INDEX IF NOT EXISTS fetch_log_lease_idx
    ON fetch_log (lease_token);

-- Distinct domain-to-domain links seen from relevant source domains, so a
-- target's relevant inlink count counts each linking domain once.
CREATE TABLE IF NOT EXISTS links (
    job_id      text NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    src_domain  text NOT NULL,
    dst_domain  text NOT NULL,
    PRIMARY KEY (job_id, src_domain, dst_domain)
);

CREATE TABLE IF NOT EXISTS events (
    id       bigserial PRIMARY KEY,
    job_id   text NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    type     text NOT NULL,
    payload  jsonb,
    at       timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS spend_daily (
    day  date PRIMARY KEY,
    usd  numeric(10, 6)
);
