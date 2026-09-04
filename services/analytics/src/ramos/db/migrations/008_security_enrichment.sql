-- 008: per-security enrichment, and the universe the enrichment workbook tracks.
--
-- Five columns of the client template report `#N/A` because Ramos does not hold
-- what they ask for. Three of the five turn out to be reachable from the vendor
-- Ramos already pays for and were simply never fetched; one is reachable only
-- through a Bloomberg terminal, which the advisor does not have and the firm
-- does. This migration is the store that lets a value arrive from either place
-- and still be quotable, because it records *which* place, *when*, and whether
-- the last attempt to renew it worked.
--
-- Two tables, deliberately different shapes, for a reason worth writing down.
--
-- `security_enrichment` is one row per (security, field, source). That is closer
-- to a key/value store than anything else in this schema, and the house style is
-- named typed columns, so it needs a defence. The defence is that the per-field
-- provenance *is* the feature. A refresh of the enrichment workbook renews some
-- fields and fails others in the same pass, and the failures must keep the value
-- they last had while saying that it is old. Four fields as twenty columns on
-- `security` could not express "the industry is current and the target price is
-- eleven days stale" at all, and a fifth field would be another migration. What
-- keeps this from being a generic bag is that `field` and `source` are both
-- CHECK-constrained to a closed vocabulary: a typo is refused by the database
-- rather than discovered by a reader six months later looking at a blank cell.
--
-- `enrichment_universe` is one row per (tenant, security): the record of which
-- securities the workbook is supposed to carry, and how many active models each
-- one is in. It exists so "does the workbook match the database" is a query
-- rather than a file parse, and so a security dropped from every model can go
-- inactive without losing the enrichment already gathered for it.
--
-- Three things this migration deliberately is not.
--
-- It is not a second opinion about anything Ramos computes. No price, no return,
-- no volatility, no Sharpe ratio, no weight. Every one of those still comes from
-- the engines, and a field Ramos can calculate is not allowed in here -- the
-- `field` CHECK is the enforcement, not a convention.
--
-- It is not tenant-scoped, for `security_enrichment`. A GICS industry is a fact
-- about the security, exactly like `security.sector_canonical` and
-- `price_bar.close`, both of which are shared across every tenant on this
-- database. Scoping it per tenant would mean two workspaces holding NVDA each
-- needing their own Bloomberg refresh of the same unchanging string.
--
-- It is not a snapshot invalidator, on the same terms as migration 007. A newly
-- imported target price does not reach back into a report somebody has quoted.

BEGIN;

-- ---------------------------------------------------------------------------
-- The values.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS security_enrichment (
    security_id  uuid NOT NULL REFERENCES security(id) ON DELETE CASCADE,

    -- The closed vocabulary. Adding a field is a migration on purpose: each one
    -- has to be wired to a template cell, a validator and a staleness rule, and
    -- a value with no validator is how `#N/A` becomes a number.
    field        text NOT NULL,

    -- Where it came from. Precedence between sources is decided in code, per
    -- field, because it differs per field: a target price is preferred from the
    -- vendor and a GICS industry is only available from Bloomberg. Storing both
    -- rather than overwriting means the fallback survives the preferred source
    -- going quiet, and the screen can say which one it used.
    source       text NOT NULL,

    -- Three typed columns rather than one text column. A date read back as text
    -- is a date nobody can compare, and the whole point of `next_pay_date` is
    -- comparing it against today. Exactly one is non-NULL for a value that
    -- exists; all three are NULL when the status says there is none.
    value_text   text,
    value_num    numeric(20,6),
    value_date   date,

    -- 'current'        the last attempt succeeded and the value is inside its
    --                  field's freshness window
    -- 'stale'          the value is real and older than that window
    -- 'refresh_failed' the last attempt returned an error or a sentinel, and the
    --                  value here is the one that last worked
    -- 'unavailable'    the source answered, definitively, that it has none
    --
    -- 'refresh_failed' is the one that earns its place. Without it, a workbook
    -- that came back `#N/A` for one ticker leaves two indistinguishable choices:
    -- overwrite a good value with nothing, or leave it looking current. Both are
    -- wrong, and the second is worse because it is invisible.
    status       text NOT NULL,

    -- When the *source* says its value is from, never when Ramos read it. For
    -- the workbook this is the refresh timestamp recorded on its control sheet;
    -- for the vendor it is the response's own date where it has one. NULL means
    -- the source does not date its answers, which is worth keeping distinct from
    -- "dated today".
    source_as_of          timestamptz,

    -- When Ramos wrote this row, and when it last tried. They differ precisely
    -- when an attempt failed: `imported_at` stays at the last success so the
    -- value's age stays readable, `last_attempt_at` moves so the failure is too.
    imported_at           timestamptz NOT NULL DEFAULT now(),
    last_attempt_at       timestamptz NOT NULL DEFAULT now(),
    last_successful_as_of timestamptz,

    -- What went wrong, in the source's own words where it has any. Bloomberg
    -- returns the string `#N/A N/A` rather than an Excel error for a field it
    -- does not carry, and the two mean different things.
    last_error            text,

    -- Which import produced this. Lets a reader tie a value on a screen back to
    -- one workbook save rather than to "some import, some time".
    fingerprint           text,

    PRIMARY KEY (security_id, field, source)
);

-- Added only when absent, NOT dropped and re-added.
--
-- Every other constraint in this file is safe to drop and re-add because its
-- vocabulary is final. This one's is not: migration 009 widens it from four
-- fields to twelve, and rows now exist carrying the wider values. A blind
-- re-add of the narrow list therefore fails against real data -- which broke
-- `jobs.migrate` entirely, since the runner keeps no ledger and re-applies every
-- file in order, so 008 raised before 009 could restate the wide constraint.
--
-- Guarded this way the file is correct in both situations it can meet: on a fresh
-- database it installs the four-field constraint and 009 replaces it moments
-- later; on this database it finds 009's constraint already in place and leaves
-- it alone. 009 remains the single authority on the vocabulary.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conname = 'se_field'
           AND conrelid = 'security_enrichment'::regclass
    ) THEN
        ALTER TABLE security_enrichment ADD CONSTRAINT se_field CHECK (
            field IN ('gics_industry', 'target_12m', 'next_pay_date',
                      'dividend_frequency'));
    END IF;
END
$$;

ALTER TABLE security_enrichment DROP CONSTRAINT IF EXISTS se_source;
ALTER TABLE security_enrichment ADD  CONSTRAINT se_source CHECK (
    source IN ('master_bloomberg_enrichment', 'unusual_whales'));

ALTER TABLE security_enrichment DROP CONSTRAINT IF EXISTS se_status;
ALTER TABLE security_enrichment ADD  CONSTRAINT se_status CHECK (
    status IN ('current', 'stale', 'refresh_failed', 'unavailable'));

-- A status that says there is no value must not be sitting on one, and a status
-- that says there is must have exactly one typed column filled. Without this the
-- no-fabrication rule is a promise the writer makes rather than one the database
-- keeps.
ALTER TABLE security_enrichment DROP CONSTRAINT IF EXISTS se_value_shape;
ALTER TABLE security_enrichment ADD  CONSTRAINT se_value_shape CHECK (
    (status = 'unavailable'
        AND value_text IS NULL AND value_num IS NULL AND value_date IS NULL)
    OR (status <> 'unavailable'
        AND (value_text IS NOT NULL)::int
          + (value_num  IS NOT NULL)::int
          + (value_date IS NOT NULL)::int = 1));

-- NaN reaches a numeric column through a cast and then poisons every average
-- downstream, exactly as `option_contract.strike` guards against in 005.
ALTER TABLE security_enrichment DROP CONSTRAINT IF EXISTS se_num_finite;
ALTER TABLE security_enrichment ADD  CONSTRAINT se_num_finite CHECK (
    value_num IS NULL OR value_num <> 'NaN'::numeric);

-- The access path is "every field for these securities", once per export.
CREATE INDEX IF NOT EXISTS security_enrichment_field_idx
    ON security_enrichment (field, security_id);

-- ---------------------------------------------------------------------------
-- The universe.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS enrichment_universe (
    tenant_id   uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE
                     DEFAULT ramos_tenant(),
    security_id uuid NOT NULL REFERENCES security(id) ON DELETE CASCADE,

    -- Whether any active model holds it *now*. False is a state, not a deletion:
    -- the row stays, and so does every enrichment value keyed on the security,
    -- because a security that leaves a model this quarter and returns next
    -- quarter should not need a second Bloomberg refresh to come back.
    is_active   boolean NOT NULL DEFAULT true,

    -- How many active models hold it. The count is what makes removal auditable:
    -- a security dropped from one model of three goes from 3 to 2 and stays
    -- active, and only a fall to 0 flips the flag.
    active_model_count integer NOT NULL DEFAULT 0,

    -- The model names, for the admin screen to show without a second query.
    -- Denormalised on purpose and never read as business logic -- the count above
    -- is the field synchronisation decides on.
    active_models text[] NOT NULL DEFAULT '{}',

    first_seen_at       timestamptz NOT NULL DEFAULT now(),
    last_seen_active_at timestamptz,
    last_synced_at      timestamptz NOT NULL DEFAULT now(),

    -- Whether the workbook on disk actually has a row for it yet. Distinct from
    -- `is_active`: a security added to a model an hour ago is active and not yet
    -- in the workbook, which is exactly the "awaiting refresh" state the admin
    -- screen has to be able to name.
    in_workbook boolean NOT NULL DEFAULT false,

    PRIMARY KEY (tenant_id, security_id)
);

ALTER TABLE enrichment_universe DROP CONSTRAINT IF EXISTS eu_count_nonneg;
ALTER TABLE enrichment_universe ADD  CONSTRAINT eu_count_nonneg CHECK (
    active_model_count >= 0);

-- The invariant the mandatory remove-from-one-model test exists to protect: a
-- security is active exactly when some active model holds it. Written as a
-- constraint so no code path can set one without the other.
ALTER TABLE enrichment_universe DROP CONSTRAINT IF EXISTS eu_active_agrees;
ALTER TABLE enrichment_universe ADD  CONSTRAINT eu_active_agrees CHECK (
    is_active = (active_model_count > 0));

CREATE INDEX IF NOT EXISTS enrichment_universe_active_idx
    ON enrichment_universe (tenant_id, is_active, security_id);

ALTER TABLE enrichment_universe ENABLE ROW LEVEL SECURITY;
ALTER TABLE enrichment_universe FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON enrichment_universe;
CREATE POLICY tenant_isolation ON enrichment_universe
    USING (tenant_id = ramos_tenant())
    WITH CHECK (tenant_id = ramos_tenant());

-- ---------------------------------------------------------------------------
-- The run log.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS enrichment_sync (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id  uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE
                    DEFAULT ramos_tenant(),
    user_id    uuid REFERENCES app_user(id) ON DELETE SET NULL,

    -- 'sync'      recomputed the universe and wrote the workbook
    -- 'reconcile' recomputed the universe from the database without writing
    -- 'import'    read a saved workbook's cached values back in
    -- 'vendor'    fetched the two fields Unusual Whales answers
    --
    -- 'vendor' exists because without it the admin screen -- the one surface
    -- built to answer "what is this workflow waiting for" -- could not say
    -- whether the vendor half of the bridge had run at all. Per-security
    -- failures were visible in the coverage table; the pass itself was not.
    kind       text NOT NULL,

    -- 'ok' | 'partial' | 'failed' | 'nothing' | 'locked'
    --
    -- 'locked' is its own outcome rather than a failure, because it is the
    -- expected one: the workbook is open in Excel most of the time somebody is
    -- using it, and a click that reports "failed" for the normal case trains a
    -- reader to ignore the word.
    status     text NOT NULL,

    added         integer NOT NULL DEFAULT 0,
    retired       integer NOT NULL DEFAULT 0,
    reactivated   integer NOT NULL DEFAULT 0,
    rows_read     integer NOT NULL DEFAULT 0,
    values_ok     integer NOT NULL DEFAULT 0,
    values_failed integer NOT NULL DEFAULT 0,

    -- The workbook's own claim about when its formulas last calculated, read off
    -- its control sheet. A date from the file, never this run's clock.
    workbook_as_of timestamptz,
    fingerprint    text,

    started_at  timestamptz NOT NULL,
    finished_at timestamptz NOT NULL DEFAULT now(),
    detail      jsonb NOT NULL DEFAULT '{}'::jsonb
);

ALTER TABLE enrichment_sync DROP CONSTRAINT IF EXISTS es_kind;
ALTER TABLE enrichment_sync ADD  CONSTRAINT es_kind CHECK (
    kind IN ('sync', 'reconcile', 'import', 'vendor'));

ALTER TABLE enrichment_sync DROP CONSTRAINT IF EXISTS es_status;
ALTER TABLE enrichment_sync ADD  CONSTRAINT es_status CHECK (
    status IN ('ok', 'partial', 'failed', 'nothing', 'locked'));

CREATE INDEX IF NOT EXISTS enrichment_sync_recent_idx
    ON enrichment_sync (tenant_id, kind, finished_at DESC);

ALTER TABLE enrichment_sync ENABLE ROW LEVEL SECURITY;
ALTER TABLE enrichment_sync FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON enrichment_sync;
CREATE POLICY tenant_isolation ON enrichment_sync
    USING (tenant_id = ramos_tenant())
    WITH CHECK (tenant_id = ramos_tenant());

-- ---------------------------------------------------------------------------
-- One new column on `security`, for a field the vendor already returns.
-- ---------------------------------------------------------------------------

-- `/api/screener/stocks` has carried `next_dividend_date` all along and the
-- ingest dropped it, exactly as it dropped `has_dividend` before the stats work
-- rescued that one. It goes on `security` rather than into `security_enrichment`
-- because it is an ordinary vendor metadata field like every other column on
-- that table, and because the enrichment store is reserved for the gap.
--
-- It is emphatically *not* trustworthy as a "next" date on its own: measured
-- against the live API, SPY's came back as 2025-06-20 -- fourteen months in the
-- past. So the column stores what the vendor said, and whoever reads it is
-- responsible for checking the date has not already gone by. A past date is not
-- a next payment.
ALTER TABLE security ADD COLUMN IF NOT EXISTS next_dividend_date date;

COMMIT;
