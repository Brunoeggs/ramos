-- Phase 7 — deliverables and monitoring.
--
-- Three of the tables this phase needs have existed since Phase 0 and were never
-- written to: `analysis_run`, `alert_rule` and `report`. Phase 7 claims all three
-- rather than adding parallel ones, which is why most of what follows is ALTER
-- rather than CREATE. Each was empty when this ran, so nothing here has to
-- migrate data.
--
-- Four tables are genuinely new, and each exists because Phase 7 requires a
-- record that cannot be reconstructed later:
--
--   monitor_evaluation  every asking of a rule, append-only. Yesterday's answer is
--                       what makes edge triggering possible, so it cannot be
--                       overwritten by today's.
--   alert_event         what fired, with the rule version and the threshold copied
--                       in rather than referenced. A foreign key to a rule that can
--                       be superseded is not a record of an event.
--   activity_event      written when something happens, by the code that does it.
--                       An activity feed inferred from current state invents history.
--   transition_plan     a blotter pinned to two versions and one valuation.
--   goal_plan           the projection assumptions, which exist nowhere else in
--                       this schema because nobody has ever been asked for them.
--
-- Everything is guarded with IF NOT EXISTS so re-running is harmless.
-- Requires PostgreSQL 15+ (NULLS NOT DISTINCT is already relied on by 001).

BEGIN;

-- ============================================ analysis_run becomes the snapshot

-- The table shipped as a cache: its UNIQUE key made a second run with the same
-- config collapse onto the first, and its `results` held one Phase 2 payload.
-- A snapshot is not a cache. Two snapshots of unchanged inputs a week apart are
-- two deliverables with two dates, and collapsing them would make a report
-- generated in March share a row — and therefore a fate — with one generated in
-- September. The uniqueness goes; `results` now holds a whole `AnalysisSnapshot`
-- across every phase it captured.

ALTER TABLE analysis_run
    ADD COLUMN IF NOT EXISTS scope                text NOT NULL DEFAULT 'portfolio_analysis',
    ADD COLUMN IF NOT EXISTS portfolio_id         uuid REFERENCES portfolio(id) ON DELETE CASCADE,
    ADD COLUMN IF NOT EXISTS portfolio_version_id uuid REFERENCES portfolio_version(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS response_id          uuid,
    ADD COLUMN IF NOT EXISTS data_fingerprint     text,
    ADD COLUMN IF NOT EXISTS status               text NOT NULL DEFAULT 'complete';

ALTER TABLE analysis_run
    DROP CONSTRAINT IF EXISTS analysis_run_subject_type_subject_id_as_of_config_hash_engi_key;

-- `as_of` was NOT NULL, which made the one snapshot the ERROR status exists to
-- record impossible to write. A snapshot whose analytics engine raised has no
-- last session to describe — that is what failed — so the insert violated the
-- constraint and the failure became a 500 instead of a stored, readable record
-- saying which engine broke. An absent as-of is now absent rather than fatal.
ALTER TABLE analysis_run ALTER COLUMN as_of DROP NOT NULL;

CREATE INDEX IF NOT EXISTS analysis_run_portfolio_idx
    ON analysis_run(portfolio_id, computed_at DESC);
CREATE INDEX IF NOT EXISTS analysis_run_scope_idx
    ON analysis_run(scope, computed_at DESC);

-- ============================================================ monitoring rules

-- `alert_rule` had a jsonb `params` bag and no version. §16 asks for typed,
-- versioned rules, and a threshold that lives in a bag is a threshold no
-- constraint can check and no query can order by. Rules become append-only
-- versions, mirroring `portfolio_version`: editing writes a new row with the same
-- `rule_key` and a higher `rule_version`, and `is_active` marks the live one.
-- The old row stays, because an alert raised last month was raised against last
-- month's threshold.

ALTER TABLE alert_rule
    ADD COLUMN IF NOT EXISTS rule_key          uuid NOT NULL DEFAULT gen_random_uuid(),
    ADD COLUMN IF NOT EXISTS rule_version      integer NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS name              text,
    ADD COLUMN IF NOT EXISTS metric            text,
    ADD COLUMN IF NOT EXISTS operator          text,
    ADD COLUMN IF NOT EXISTS threshold         numeric(20,10),
    ADD COLUMN IF NOT EXISTS clear_threshold   numeric(20,10),
    ADD COLUMN IF NOT EXISTS trigger_mode      text NOT NULL DEFAULT 'edge',
    ADD COLUMN IF NOT EXISTS version_mode      text NOT NULL DEFAULT 'current',
    ADD COLUMN IF NOT EXISTS pinned_version_id uuid REFERENCES portfolio_version(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS config_hash       text,
    ADD COLUMN IF NOT EXISTS created_at        timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS superseded_at     timestamptz;

-- The shipped CHECK allowed four kinds naming four specific alerts. Phase 7
-- monitors fourteen metrics through one mechanism, so the kind names the
-- mechanism and the metric column names the figure.
ALTER TABLE alert_rule DROP CONSTRAINT IF EXISTS al_kind;
ALTER TABLE alert_rule ADD CONSTRAINT al_kind CHECK (kind IN
    ('drift','risk_threshold','concentration','drawdown','metric_threshold'));
ALTER TABLE alert_rule DROP CONSTRAINT IF EXISTS al_operator;
ALTER TABLE alert_rule ADD CONSTRAINT al_operator CHECK
    (operator IS NULL OR operator IN ('above','below'));
ALTER TABLE alert_rule DROP CONSTRAINT IF EXISTS al_trigger;
ALTER TABLE alert_rule ADD CONSTRAINT al_trigger CHECK
    (trigger_mode IN ('edge','level'));
ALTER TABLE alert_rule DROP CONSTRAINT IF EXISTS al_version_mode;
ALTER TABLE alert_rule ADD CONSTRAINT al_version_mode CHECK
    (version_mode IN ('current','pinned'));

CREATE UNIQUE INDEX IF NOT EXISTS alert_rule_version_idx
    ON alert_rule(rule_key, rule_version);
-- At most one live version of a rule, the same partial-unique trick
-- `portfolio_one_current_idx` uses. Without it a double submit produces two
-- active rules that both fire, and the duplicate looks like a monitoring bug.
CREATE UNIQUE INDEX IF NOT EXISTS alert_rule_one_active_idx
    ON alert_rule(rule_key) WHERE is_active;
CREATE INDEX IF NOT EXISTS alert_rule_subject_idx
    ON alert_rule(subject_id) WHERE is_active;

-- ======================================================== monitor evaluations

CREATE TABLE IF NOT EXISTS monitor_evaluation (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    rule_id              uuid REFERENCES alert_rule(id) ON DELETE SET NULL,
    rule_key             uuid NOT NULL,
    rule_version         integer NOT NULL,
    portfolio_id         uuid NOT NULL REFERENCES portfolio(id) ON DELETE CASCADE,
    -- Recorded even when the rule follows "current". §50: an evaluation that says
    -- only "current" becomes wrong the moment a new version is saved.
    portfolio_version_id uuid REFERENCES portfolio_version(id) ON DELETE SET NULL,
    portfolio_version_no integer,
    snapshot_id          uuid REFERENCES analysis_run(id) ON DELETE SET NULL,
    evaluated_at         timestamptz NOT NULL DEFAULT now(),
    status               text NOT NULL,
    metric               text NOT NULL,
    metric_status        text NOT NULL,
    value                numeric(24,10),
    threshold            numeric(24,10),
    clear_threshold      numeric(24,10),
    operator             text,
    condition_result     text NOT NULL,
    alert_fired          boolean NOT NULL DEFAULT false,
    detail               jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS monitor_evaluation_rule_idx
    ON monitor_evaluation(rule_key, evaluated_at DESC);
CREATE INDEX IF NOT EXISTS monitor_evaluation_portfolio_idx
    ON monitor_evaluation(portfolio_id, evaluated_at DESC);

-- ============================================================== alert events

CREATE TABLE IF NOT EXISTS alert_event (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    rule_id              uuid REFERENCES alert_rule(id) ON DELETE SET NULL,
    -- The rule's identity and the threshold are copied, not referenced. What the
    -- alert says must stay true after the rule is edited.
    rule_key             uuid NOT NULL,
    rule_version         integer NOT NULL,
    evaluation_id        uuid REFERENCES monitor_evaluation(id) ON DELETE SET NULL,
    portfolio_id         uuid NOT NULL REFERENCES portfolio(id) ON DELETE CASCADE,
    portfolio_version_id uuid REFERENCES portfolio_version(id) ON DELETE SET NULL,
    portfolio_version_no integer,
    snapshot_id          uuid REFERENCES analysis_run(id) ON DELETE SET NULL,
    metric               text NOT NULL,
    transition           text NOT NULL,
    value                numeric(24,10),
    threshold            numeric(24,10) NOT NULL,
    operator             text NOT NULL,
    message              text NOT NULL,
    created_at           timestamptz NOT NULL DEFAULT now(),
    acknowledged_at      timestamptz,
    CONSTRAINT ae_transition CHECK (transition IN ('opened','cleared','reminder'))
);

CREATE INDEX IF NOT EXISTS alert_event_portfolio_idx
    ON alert_event(portfolio_id, created_at DESC);
CREATE INDEX IF NOT EXISTS alert_event_open_idx
    ON alert_event(rule_key, created_at DESC);

-- ============================================================ activity events

CREATE TABLE IF NOT EXISTS activity_event (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id        uuid REFERENCES app_user(id) ON DELETE CASCADE,
    kind           text NOT NULL,
    summary        text NOT NULL,
    portfolio_id   uuid REFERENCES portfolio(id) ON DELETE CASCADE,
    ref_type       text NOT NULL DEFAULT '',
    ref_id         uuid,
    detail         jsonb NOT NULL DEFAULT '{}'::jsonb,
    occurred_at    timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS activity_event_time_idx ON activity_event(occurred_at DESC);
CREATE INDEX IF NOT EXISTS activity_event_portfolio_idx
    ON activity_event(portfolio_id, occurred_at DESC);

-- =========================================================== transition plans

CREATE TABLE IF NOT EXISTS transition_plan (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id           uuid REFERENCES app_user(id) ON DELETE CASCADE,
    -- Both sides are pinned versions. Reading an old transition must never
    -- resolve "current" again.
    source_version_id uuid NOT NULL REFERENCES portfolio_version(id) ON DELETE CASCADE,
    target_version_id uuid NOT NULL REFERENCES portfolio_version(id) ON DELETE CASCADE,
    valuation_date    date NOT NULL,
    nav               numeric(24,4) NOT NULL,
    share_policy      text NOT NULL DEFAULT 'fractional',
    status            text NOT NULL,
    config_hash       text NOT NULL,
    result            jsonb NOT NULL,
    created_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT tp_policy CHECK (share_policy IN ('fractional','whole'))
);

CREATE INDEX IF NOT EXISTS transition_plan_source_idx
    ON transition_plan(source_version_id, created_at DESC);

-- ================================================================ goal plans

-- Nothing in this schema has ever recorded what an investor's money is for. The
-- questionnaire captures a horizon *bucket* used to cap risk tolerance; it holds
-- no amount, no date and no contribution. So a projection needs its own inputs,
-- and every column here is a number a person types. None is derived from a
-- portfolio, a price series or a questionnaire answer.
CREATE TABLE IF NOT EXISTS goal_plan (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id              uuid REFERENCES app_user(id) ON DELETE CASCADE,
    subject_type         text NOT NULL DEFAULT 'user',
    subject_id           uuid,
    portfolio_id         uuid REFERENCES portfolio(id) ON DELETE SET NULL,
    label                text NOT NULL DEFAULT '',
    starting_wealth      numeric(24,4) NOT NULL,
    goal_amount          numeric(24,4) NOT NULL,
    horizon_years        numeric(8,2)  NOT NULL,
    expected_return      numeric(10,6) NOT NULL,
    expected_volatility  numeric(10,6) NOT NULL,
    annual_contribution  numeric(24,4) NOT NULL DEFAULT 0,
    contribution_growth  numeric(10,6) NOT NULL DEFAULT 0,
    annual_withdrawal    numeric(24,4) NOT NULL DEFAULT 0,
    inflation            numeric(10,6) NOT NULL DEFAULT 0,
    created_at           timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT gp_subject CHECK (subject_type IN ('user','client','household'))
);

CREATE INDEX IF NOT EXISTS goal_plan_subject_idx ON goal_plan(subject_id, created_at DESC);

-- ======================================================== fund expense ratios

-- The column shipped as numeric(8,5) and the vendor's figures do not fit it.
-- SPY's expense ratio is 0.0945% — 0.000945 as a fraction — which numeric(8,5)
-- rounds to 0.00095, reporting 9.5 basis points for a fund that charges 9.45.
-- Half a basis point is small until it is multiplied by a portfolio's weight and
-- presented as a cost, so the column is widened rather than the number rounded.
--
-- Note for anyone writing this column: the vendor returns a **percent**
-- ('0.0945'), not a fraction. Stored as a fraction, so the ingest divides by 100.
-- Storing the vendor's number as-is would report SPY as charging 9.45%.
ALTER TABLE security ALTER COLUMN expense_ratio TYPE numeric(10,7);

-- =================================================================== reports

ALTER TABLE report
    ADD COLUMN IF NOT EXISTS snapshot_id          uuid REFERENCES analysis_run(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS portfolio_id         uuid REFERENCES portfolio(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS portfolio_version_id uuid REFERENCES portfolio_version(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS title                text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS template_version     text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS status               text NOT NULL DEFAULT 'ready',
    -- 'preserved' renders the model composed at generation time — the document as
    -- it was sent. 'recomposed' re-runs today's composer over the same snapshot:
    -- identical numbers, current wording. Which one a stored report uses is
    -- recorded rather than left to the reader to work out.
    ADD COLUMN IF NOT EXISTS retention            text NOT NULL DEFAULT 'preserved';

ALTER TABLE report DROP CONSTRAINT IF EXISTS rp_kind;
ALTER TABLE report ADD CONSTRAINT rp_kind CHECK (kind IN
    ('proposal','snapshot','portfolio_analysis','risk','alignment','scenario'));
ALTER TABLE report DROP CONSTRAINT IF EXISTS rp_retention;
ALTER TABLE report ADD CONSTRAINT rp_retention CHECK
    (retention IN ('preserved','recomposed'));

CREATE INDEX IF NOT EXISTS report_created_idx ON report(created_at DESC);
CREATE INDEX IF NOT EXISTS report_portfolio_idx ON report(portfolio_id, created_at DESC);

COMMIT;
