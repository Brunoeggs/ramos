-- ---------------------------------------------------------------------------
-- Enrichment generations and snapshots.
--
-- The storage half of the Bloomberg handoff described in
-- docs/enrichment-handoff.md. It answers two questions that today have no
-- answer at all:
--
--   "which securities must be refreshed?"   -> enrichment_universe_generation
--   "which values did that export quote?"   -> enrichment_snapshot
--
-- WHY THIS IS NEEDED AT ALL. Enrichment currently has no version concept.
-- `enrichment_universe` is recomputed from a query and carries no generation;
-- `security_enrichment` is keyed (security_id, field, source) and MUTATED IN
-- PLACE, newest wins. The export reads that store live, so two exports minutes
-- apart can quote different values with nothing recording which was which. On
-- one machine that was tolerable. With the refresh happening on a different
-- computer from the application, it is not: there has to be something for the
-- workstation to name when it says "these are the values for generation 37".
--
-- WHAT IS NOT CHANGED. `security_enrichment` keeps its current job exactly --
-- the latest known value per security, shared across tenants because a
-- Bloomberg reading is a fact about a security rather than about a workspace.
-- Nothing here alters it, and no engine may read either it or these tables
-- (tests/test_domain_isolation.py).
--
-- Idempotent, like every migration here.
-- ---------------------------------------------------------------------------

BEGIN;

-- ---------------------------------------------------------------------------
-- Which securities must be refreshed.
--
-- A generation is inserted only when the CONTENT changes. `sync_quietly` runs
-- as a background task from eleven mutating handlers -- every model save, every
-- position edit -- and most of those do not change the union at all. If every
-- sync advanced the generation, the workstation agent would rebuild the
-- workbook continuously and the operator would never reach a stable file to
-- refresh.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS enrichment_universe_generation (
    tenant_id      uuid        NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,

    -- Monotonic per tenant, assigned by the writer as max+1 under the sync
    -- advisory lock. Not a global sequence: a workspace's generations should
    -- read 1, 2, 3 rather than skipping every number another workspace used.
    generation     bigint      NOT NULL,

    -- sha256 over the sorted (security_id, ticker) set. The IDENTITY of the
    -- universe, and what a returning payload is checked against -- so a
    -- workbook built from a different set cannot be accepted under this
    -- generation's number.
    universe_hash  text        NOT NULL,

    -- The workbook layout and field set. A SECOND, independent rebuild trigger:
    -- a Ramos upgrade that changes the sheet must rebuild the workbook even
    -- when the securities are identical. The agent rebuilds if either this or
    -- the generation differs from its local file's stamp.
    --
    -- Deliberately NOT covering the rolling date windows. The prior-year and
    -- trailing-beta windows roll daily, so the BQL formula text differs every
    -- morning; folding that in here would advance the generation every day and
    -- make every in-flight refresh look stale. A generation answers WHICH
    -- SECURITIES. When you refreshed is recorded on the snapshot instead.
    spec_version   text        NOT NULL,

    security_count integer     NOT NULL,
    computed_at    timestamptz NOT NULL DEFAULT now(),

    PRIMARY KEY (tenant_id, generation)
);

ALTER TABLE enrichment_universe_generation
    DROP CONSTRAINT IF EXISTS eug_generation_positive;
ALTER TABLE enrichment_universe_generation
    ADD  CONSTRAINT eug_generation_positive CHECK (generation > 0);

ALTER TABLE enrichment_universe_generation
    DROP CONSTRAINT IF EXISTS eug_count_nonneg;
ALTER TABLE enrichment_universe_generation
    ADD  CONSTRAINT eug_count_nonneg CHECK (security_count >= 0);

-- The same universe must not be recorded under two numbers. Without this, a
-- concurrent sync could insert generation N+1 identical to N, and the agent
-- would rebuild a workbook that is byte-for-byte what it already holds.
CREATE UNIQUE INDEX IF NOT EXISTS enrichment_universe_generation_hash_idx
    ON enrichment_universe_generation (tenant_id, universe_hash, spec_version);

ALTER TABLE enrichment_universe_generation ENABLE ROW LEVEL SECURITY;
ALTER TABLE enrichment_universe_generation FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON enrichment_universe_generation;
CREATE POLICY tenant_isolation ON enrichment_universe_generation
    USING (tenant_id = ramos_tenant())
    WITH CHECK (tenant_id = ramos_tenant());

-- ---------------------------------------------------------------------------
-- What an export quotes.
--
-- Frozen once activated. Exactly one active per tenant, and that is enforced by
-- a partial unique index rather than by the code that writes it -- which is
-- what makes "a failed import never replaces the last good snapshot" a property
-- of the database rather than a promise in a docstring.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS enrichment_snapshot (
    id                  uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id           uuid        NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,

    -- The universe generation these values were refreshed AGAINST. May be older
    -- than the tenant's current generation -- see docs/enrichment-handoff.md
    -- section 4. That is a labelled state, not an error.
    generation          bigint      NOT NULL,
    spec_version        text        NOT NULL,
    universe_hash       text        NOT NULL,

    status              text        NOT NULL DEFAULT 'building',

    -- sha256 of the submitted values. Makes a retry idempotent: the same
    -- fingerprint for the same generation is a no-op returning this row.
    payload_fingerprint text        NOT NULL,

    -- 'browser' (A', an operator uploading) or 'agent' (C). Recorded because
    -- "how did this arrive" is the first question when one disagrees with the
    -- workbook somebody has open.
    transport           text        NOT NULL,

    submitted_by        uuid        REFERENCES app_user(id) ON DELETE SET NULL,
    api_key_id          uuid        REFERENCES api_key(id)  ON DELETE SET NULL,

    created_at          timestamptz NOT NULL DEFAULT now(),
    activated_at        timestamptz,
    superseded_at       timestamptz,

    value_count         integer     NOT NULL DEFAULT 0,
    covered_securities  integer     NOT NULL DEFAULT 0,

    -- Refusal reasons, uncovered tickers, per-field counts. Reported, never
    -- consulted for a decision.
    notes               jsonb       NOT NULL DEFAULT '{}'::jsonb
);

ALTER TABLE enrichment_snapshot DROP CONSTRAINT IF EXISTS es_snap_status;
ALTER TABLE enrichment_snapshot ADD  CONSTRAINT es_snap_status CHECK (
    status IN ('building', 'active', 'superseded', 'rejected'));

ALTER TABLE enrichment_snapshot DROP CONSTRAINT IF EXISTS es_snap_transport;
ALTER TABLE enrichment_snapshot ADD  CONSTRAINT es_snap_transport CHECK (
    transport IN ('browser', 'agent'));

ALTER TABLE enrichment_snapshot DROP CONSTRAINT IF EXISTS es_snap_generation;
ALTER TABLE enrichment_snapshot ADD  CONSTRAINT es_snap_generation CHECK (
    generation > 0);

-- An active snapshot has been activated; a rejected one never was. Stops the
-- two impossible rows: an active snapshot with no activation time, and a
-- rejected one carrying one.
ALTER TABLE enrichment_snapshot DROP CONSTRAINT IF EXISTS es_snap_times_agree;
ALTER TABLE enrichment_snapshot ADD  CONSTRAINT es_snap_times_agree CHECK (
    (status = 'building'   AND activated_at IS NULL     AND superseded_at IS NULL)
 OR (status = 'rejected'   AND activated_at IS NULL     AND superseded_at IS NULL)
 OR (status = 'active'     AND activated_at IS NOT NULL AND superseded_at IS NULL)
 OR (status = 'superseded' AND activated_at IS NOT NULL AND superseded_at IS NOT NULL));

-- THE GUARANTEE. At most one active snapshot per workspace, enforced by the
-- database. Activation is one UPDATE behind this index, so two submissions
-- racing produce one winner and one serialization failure -- never two actives,
-- and never a window in which there is none.
CREATE UNIQUE INDEX IF NOT EXISTS enrichment_snapshot_one_active_idx
    ON enrichment_snapshot (tenant_id) WHERE status = 'active';

-- The read path is "the active snapshot for this tenant", once per export.
CREATE INDEX IF NOT EXISTS enrichment_snapshot_tenant_idx
    ON enrichment_snapshot (tenant_id, generation DESC, created_at DESC);

ALTER TABLE enrichment_snapshot ENABLE ROW LEVEL SECURITY;
ALTER TABLE enrichment_snapshot FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON enrichment_snapshot;
CREATE POLICY tenant_isolation ON enrichment_snapshot
    USING (tenant_id = ramos_tenant())
    WITH CHECK (tenant_id = ramos_tenant());

-- ---------------------------------------------------------------------------
-- The values inside a snapshot.
--
-- No tenant column: it inherits through snapshot_id, the way `position`
-- inherits through portfolio_version in migration 004. The policy walks the
-- ownership path explicitly so a reader of the SQL can see it.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS enrichment_snapshot_value (
    snapshot_id  uuid        NOT NULL
                             REFERENCES enrichment_snapshot(id) ON DELETE CASCADE,
    security_id  uuid        NOT NULL REFERENCES security(id) ON DELETE CASCADE,
    field        text        NOT NULL,
    source       text        NOT NULL,

    value_text   text,
    value_num    numeric(20,6),
    value_date   date,

    status       text        NOT NULL,
    source_as_of timestamptz,

    PRIMARY KEY (snapshot_id, security_id, field, source)
);

-- EXACTLY the vocabulary `security_enrichment.se_field` closes, and the first
-- draft of this migration got four of the twelve wrong by typing them from
-- memory -- `target_price` for `target_12m`, `sharpe_ratio` for `sharpe`,
-- `annual_yield` for `annual_dividend`, `dividend_yield` for
-- `dividend_per_share`. Every one of those four would have been silently
-- rejected at write time, which is a snapshot missing four columns and a
-- workbook reporting absences the master actually held.
--
-- So it is DERIVED rather than retyped: the list is read off the existing
-- constraint at migration time. Two enumerations of one vocabulary is how they
-- come to disagree, and `enrichment.Field` is the single source both follow.
DO $$
DECLARE
    field_list text;
BEGIN
    SELECT substring(pg_get_constraintdef(oid) from 'ARRAY\[(.*)\]')
      INTO field_list
      FROM pg_constraint
     WHERE conname = 'se_field';

    IF field_list IS NULL THEN
        RAISE EXCEPTION 'se_field constraint not found; migration 008 must run first';
    END IF;

    EXECUTE 'ALTER TABLE enrichment_snapshot_value DROP CONSTRAINT IF EXISTS esv_field';
    EXECUTE format(
        'ALTER TABLE enrichment_snapshot_value ADD CONSTRAINT esv_field '
        'CHECK (field = ANY (ARRAY[%s]))', field_list);
END $$;

ALTER TABLE enrichment_snapshot_value DROP CONSTRAINT IF EXISTS esv_source;
ALTER TABLE enrichment_snapshot_value ADD  CONSTRAINT esv_source CHECK (
    source IN ('master_bloomberg_enrichment', 'unusual_whales'));

ALTER TABLE enrichment_snapshot_value DROP CONSTRAINT IF EXISTS esv_status;
ALTER TABLE enrichment_snapshot_value ADD  CONSTRAINT esv_status CHECK (
    status IN ('current', 'stale', 'refresh_failed', 'unavailable'));

-- The no-fabrication rule, kept by the database exactly as security_enrichment
-- keeps it: a status saying there is no value must not be sitting on one, and a
-- status saying there is must have exactly one typed column filled.
ALTER TABLE enrichment_snapshot_value DROP CONSTRAINT IF EXISTS esv_value_shape;
ALTER TABLE enrichment_snapshot_value ADD  CONSTRAINT esv_value_shape CHECK (
    (status = 'unavailable'
        AND value_text IS NULL AND value_num IS NULL AND value_date IS NULL)
    OR (status <> 'unavailable'
        AND (value_text IS NOT NULL)::int
          + (value_num  IS NOT NULL)::int
          + (value_date IS NOT NULL)::int = 1));

ALTER TABLE enrichment_snapshot_value DROP CONSTRAINT IF EXISTS esv_num_finite;
ALTER TABLE enrichment_snapshot_value ADD  CONSTRAINT esv_num_finite CHECK (
    value_num IS NULL OR value_num <> 'NaN'::numeric);

CREATE INDEX IF NOT EXISTS enrichment_snapshot_value_field_idx
    ON enrichment_snapshot_value (snapshot_id, field, security_id);

ALTER TABLE enrichment_snapshot_value ENABLE ROW LEVEL SECURITY;
ALTER TABLE enrichment_snapshot_value FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON enrichment_snapshot_value;
CREATE POLICY tenant_isolation ON enrichment_snapshot_value
    USING (EXISTS (SELECT 1 FROM enrichment_snapshot s
                    WHERE s.id = enrichment_snapshot_value.snapshot_id
                      AND s.tenant_id = ramos_tenant()))
    WITH CHECK (EXISTS (SELECT 1 FROM enrichment_snapshot s
                         WHERE s.id = enrichment_snapshot_value.snapshot_id
                           AND s.tenant_id = ramos_tenant()));

-- ---------------------------------------------------------------------------
-- The workstation agent's last check-in.
--
-- OBSERVABILITY ONLY. No decision reads this table. An agent that has never
-- reported is neither trusted nor distrusted -- every submission is validated
-- on its own terms, against the generation and hash it declares. This exists so
-- the admin screen can say "the workstation agent last checked in 4 minutes ago
-- and is on generation 37", which is the difference between a quiet system and
-- a broken one.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS enrichment_agent_state (
    tenant_id         uuid        NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
    agent_id          text        NOT NULL,
    last_poll_at      timestamptz,
    known_generation  bigint,
    workbook_built_at timestamptz,
    last_submit_at    timestamptz,
    last_result       text,
    PRIMARY KEY (tenant_id, agent_id)
);

ALTER TABLE enrichment_agent_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE enrichment_agent_state FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON enrichment_agent_state;
CREATE POLICY tenant_isolation ON enrichment_agent_state
    USING (tenant_id = ramos_tenant())
    WITH CHECK (tenant_id = ramos_tenant());

COMMIT;
