-- 007: a record of on-demand vendor refreshes.
--
-- Nothing in this schema has ever recorded "somebody asked for current data, and
-- this is what came back". Freshness was scattered across three columns that each
-- answer a narrower question: `security.updated_at` is bumped by any metadata
-- write, `price_bar.fetched_at` is per bar rather than per security, and
-- `adjustment_classification.computed_at` times a classification run. None of
-- them can answer "was the refresh the reader just clicked successful, partial or
-- failed", and a screen that cannot answer that has only two honest options: say
-- nothing, or lie. So the run gets a row.
--
-- Three things this table deliberately is not.
--
-- It is not a cache. Nothing reads a figure out of it; every analytical number
-- still comes from `price_bar`, `corporate_action` and the engines. It records
-- what happened to a fetch, not what the fetch found.
--
-- It is not a job queue. This application has no scheduler, no worker and no
-- background task, and Phase 7 already wrote that down as a deliberate absence.
-- A refresh happens inside the request that asked for it and this row is written
-- when it finishes.
--
-- It is not a snapshot invalidator. Phase 7's `analysis_run` and `report` rows
-- stay exactly as they were: a refreshed price does not reach back into a figure
-- somebody already quoted. That separation is the whole reason a report is worth
-- quoting, and a refresh that mutated one would destroy it.

CREATE TABLE IF NOT EXISTS data_refresh (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE
                        DEFAULT ramos_tenant(),
    portfolio_id   uuid NOT NULL REFERENCES portfolio(id) ON DELETE CASCADE,
    user_id        uuid REFERENCES app_user(id) ON DELETE SET NULL,

    -- 'updated' every requested security came back; 'partial' some did and some
    -- did not; 'failed' none did; 'nothing' the model holds no securities to
    -- refresh; 'refused' it holds too many to do inside one request.
    --
    -- All five, and the last two were nearly left out. The argument for leaving
    -- them out was that a run which never called the vendor is not a fact about
    -- the vendor. True, and beside the point: it is a fact about the reader's
    -- click, and a click whose outcome is not recorded anywhere is a button that
    -- silently does nothing. Recording all five means one mechanism carries every
    -- outcome to the screen instead of three going through this table and two
    -- going through a message nobody ever reads.
    --
    -- No 'ok' and no boolean: the middle case is the one the reader most needs
    -- told, and a boolean cannot hold it.
    status         text NOT NULL,

    requested      integer NOT NULL DEFAULT 0,
    succeeded      integer NOT NULL DEFAULT 0,
    failed         integer NOT NULL DEFAULT 0,

    -- The latest regular-session bar this portfolio's securities have *after* the
    -- run, read back from `price_bar` rather than assumed from the response. A
    -- vendor that answers 200 with nothing new leaves this unmoved, which is the
    -- fact worth showing: the request succeeded and the data did not advance.
    price_through  date,

    bars_written   integer NOT NULL DEFAULT 0,
    actions_written integer NOT NULL DEFAULT 0,
    duration_ms    integer,

    -- Per-security outcomes, one entry per requested ticker, including the
    -- explained vendor error where there was one. This is what lets the screen
    -- name which security failed instead of reporting a count.
    detail         jsonb NOT NULL DEFAULT '{}'::jsonb,

    started_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT dr_status CHECK (
        status IN ('updated', 'partial', 'failed', 'nothing', 'refused')),
    CONSTRAINT dr_counts CHECK (
        requested >= 0 AND succeeded >= 0 AND failed >= 0
        AND succeeded + failed <= requested)
);

-- Re-added rather than only declared above, because `ramos.jobs.migrate`
-- re-executes every file and `CREATE TABLE IF NOT EXISTS` skips a table that
-- already exists — so a database created before the status set was widened would
-- keep the narrower constraint forever and refuse a legitimate 'refused' row.
ALTER TABLE data_refresh DROP CONSTRAINT IF EXISTS dr_status;
ALTER TABLE data_refresh ADD  CONSTRAINT dr_status CHECK (
    status IN ('updated', 'partial', 'failed', 'nothing', 'refused'));

-- A run may only reference a portfolio in its own tenant, and the database is
-- what enforces it rather than the caller.
--
-- `portfolio_id` alone would have been a plain existence check: a row could name
-- another tenant's portfolio and the FK would accept it. Nothing in the shipped
-- code does that — `api/models.py` resolves the model through the tenant-scoped
-- connection before writing — but that makes the guarantee a property of one
-- call site rather than of the schema, and a second caller inherits none of it.
-- The composite reference needs a unique constraint on the parent to point at;
-- `portfolio.id` is already the primary key, so `(id, tenant_id)` is unique for
-- free and the extra index is the price of making the invariant checkable.
-- Order matters here, and the original order made this file un-re-runnable.
--
-- `dr_portfolio_same_tenant` is a foreign key *pointing at* the unique index
-- `portfolio_id_tenant_key` backs. On a fresh database the child does not exist
-- yet, so dropping the parent first is harmless and the file appears to work. On
-- the second run the child does exist, and `DROP CONSTRAINT IF EXISTS` on the
-- parent fails outright -- `IF EXISTS` suppresses "does not exist", not "other
-- objects depend on it". Postgres then rolls the whole file back, and because
-- `jobs.migrate` stops at the first failing file, **every later migration is
-- blocked too**: 008 could not be applied until this was fixed.
--
-- That is exactly the failure `jobs/migrate.py`'s "running it twice is running
-- it once" contract exists to prevent, and it had been silently untrue since
-- this file shipped -- invisible because nobody re-ran migrations on a database
-- that already had 007.
--
-- So the child goes first. Dropping a foreign key and re-adding it a few
-- statements later is free inside one transaction.
ALTER TABLE data_refresh DROP CONSTRAINT IF EXISTS data_refresh_portfolio_id_fkey;
ALTER TABLE data_refresh DROP CONSTRAINT IF EXISTS dr_portfolio_same_tenant;

ALTER TABLE portfolio DROP CONSTRAINT IF EXISTS portfolio_id_tenant_key;
ALTER TABLE portfolio ADD  CONSTRAINT portfolio_id_tenant_key UNIQUE (id, tenant_id);

ALTER TABLE data_refresh ADD  CONSTRAINT dr_portfolio_same_tenant
    FOREIGN KEY (portfolio_id, tenant_id)
    REFERENCES portfolio (id, tenant_id) ON DELETE CASCADE;

-- The access path is "the most recent refresh of this portfolio", which is what
-- the topbar control reads on every workspace request. Tenant first, matching
-- migration 004's rule for every other index in this schema.
CREATE INDEX IF NOT EXISTS data_refresh_recent_idx
    ON data_refresh (tenant_id, portfolio_id, finished_at DESC);

-- Row-level security, FORCEd, on the same terms as the thirteen directly-owned
-- tables in migration 004. `portfolio_id` is not the ownership path here: the
-- tenant column is on the row and defaults to the connection's tenant, so a run
-- cannot be written into a tenant the connection is not acting for, and with no
-- tenant in scope the NOT NULL refuses the row rather than inventing one.
ALTER TABLE data_refresh ENABLE ROW LEVEL SECURITY;
ALTER TABLE data_refresh FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON data_refresh;
CREATE POLICY tenant_isolation ON data_refresh
    USING (tenant_id = ramos_tenant())
    WITH CHECK (tenant_id = ramos_tenant());
