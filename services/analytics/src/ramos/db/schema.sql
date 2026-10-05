-- Ramos — Phase 0 schema (data spine + portfolio skeleton)
--
-- Conventions:
--   * Multi-user from the first migration. Ownership columns exist now so that
--     authorization lands in Phase 8 as policy, not a schema rewrite.
--   * Portfolios are VERSIONED. Positions hang off a version, never the portfolio,
--     so every stored analysis is reproducible and a sent proposal cannot change.
--   * Every price bar records its session and adjustment state (findings 01 and 02).
--
-- Requires PostgreSQL 14+.

BEGIN;

CREATE EXTENSION IF NOT EXISTS "pgcrypto";  -- gen_random_uuid()

-- ============================================================ identity

CREATE TABLE app_user (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email         text        NOT NULL UNIQUE,
    name          text,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE user_preferences (
    user_id                  uuid PRIMARY KEY REFERENCES app_user(id) ON DELETE CASCADE,
    default_window           text    NOT NULL DEFAULT 'max',
    default_rebalance_policy text    NOT NULL DEFAULT 'quarterly',
    default_benchmark_id     uuid,
    return_basis             text    NOT NULL DEFAULT 'total_return',
    risk_free_tenor          text    NOT NULL DEFAULT '3month',
    base_currency            char(3) NOT NULL DEFAULT 'USD',
    CONSTRAINT pref_basis CHECK (return_basis IN ('total_return','price_return'))
);

-- A client is a LABEL, not a login: advisors group portfolios and address
-- proposals. No credentials, no invite flow, no client-facing surface.
CREATE TABLE client (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id    uuid NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    name       text NOT NULL,
    notes      text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE household (
    id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    name    text NOT NULL
);

-- Investor risk tolerance (Phase 5). Present now so the alignment loop that the
-- brief was missing has somewhere to live.
CREATE TABLE risk_profile (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    subject_type          text NOT NULL,
    subject_id            uuid NOT NULL,
    questionnaire_version text NOT NULL,
    responses             jsonb NOT NULL,
    tolerance_score       numeric(5,2),
    computed_at           timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT rp_subject CHECK (subject_type IN ('user','client','household'))
);

-- ============================================================ securities

CREATE TABLE security (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ticker             text NOT NULL UNIQUE,
    name               text,
    short_name         text,
    asset_type         text NOT NULL DEFAULT 'equity',
    issue_type         text,
    exchange           text,
    currency           char(3) NOT NULL DEFAULT 'USD',
    country            text,

    -- Finding 05: three incompatible vendor taxonomies. Canonical value is what the
    -- app uses; the raw value and its source are kept so mappings stay auditable.
    sector_canonical   text NOT NULL DEFAULT 'Unclassified',
    industry_canonical text,
    sector_raw         text,
    sector_raw_source  text,

    cik                text,
    isin               text,
    cusip              text,
    market_cap         numeric(24,2),
    shares_outstanding numeric(24,2),
    avg30_volume       numeric(20,2),

    -- ETF-only
    expense_ratio      numeric(8,5),
    holdings_count     integer,
    inception_date     date,

    -- Data-availability window. ipo_date sets the floor for any portfolio holding it.
    ipo_date           date,
    delisting_date     date,
    is_active          boolean NOT NULL DEFAULT true,

    has_options        boolean,
    has_dividend       boolean,
    logo_url           text,
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT sec_asset_type CHECK (asset_type IN
        ('equity','etf','fund','option','cash','crypto','index','other'))
);

CREATE INDEX security_sector_idx ON security(sector_canonical);
CREATE INDEX security_asset_type_idx ON security(asset_type);

-- Audit trail for taxonomy normalization: every raw label we have ever seen.
CREATE TABLE sector_map (
    raw_value          text NOT NULL,
    raw_source         text NOT NULL,
    canonical_sector   text NOT NULL,
    canonical_industry text,
    PRIMARY KEY (raw_value, raw_source)
);

CREATE TABLE security_fundamentals (
    security_id       uuid NOT NULL REFERENCES security(id) ON DELETE CASCADE,
    as_of             date NOT NULL,
    pe_ratio          numeric(14,4),
    forward_pe        numeric(14,4),
    price_to_book     numeric(14,4),
    peg_ratio         numeric(14,4),
    dividend_yield    numeric(10,6),
    profit_margin     numeric(10,6),
    return_on_equity  numeric(10,6),
    return_on_assets  numeric(10,6),
    ebitda            numeric(24,2),
    revenue_ttm       numeric(24,2),
    book_value        numeric(14,4),
    PRIMARY KEY (security_id, as_of)
);

-- ============================================================ market data

-- Finding 01: the vendor returns one row per session per date. We persist the
-- regular session only, but keep the column so the invariant is explicit and a
-- future intraday need does not require a migration.
CREATE TABLE price_bar (
    security_id      uuid NOT NULL REFERENCES security(id) ON DELETE CASCADE,
    day              date NOT NULL,
    session          char(2) NOT NULL DEFAULT 'r',
    open             numeric(20,6),
    high             numeric(20,6),
    low              numeric(20,6),
    close            numeric(20,6) NOT NULL,
    volume           numeric(20,2),

    -- Finding 02: what this series already accounts for. Never assumed.
    adjustment_state text NOT NULL DEFAULT 'unknown',
    source           text NOT NULL DEFAULT 'unusual_whales',
    fetched_at       timestamptz NOT NULL DEFAULT now(),

    PRIMARY KEY (security_id, day, session),
    CONSTRAINT bar_session CHECK (session IN ('r','pr','po')),
    CONSTRAINT bar_close_positive CHECK (close > 0),
    CONSTRAINT bar_adjustment CHECK (adjustment_state IN
        ('raw','split_adjusted','total_return','unknown'))
);

CREATE INDEX price_bar_day_idx ON price_bar(day);

CREATE TABLE corporate_action (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    security_id    uuid NOT NULL REFERENCES security(id) ON DELETE CASCADE,
    action_type    text NOT NULL,
    effective_date date NOT NULL,
    split_factor   numeric(14,6),
    amount         numeric(20,6),
    -- Vendor dividend amounts are quoted in their own era's share basis.
    amount_on_current_basis numeric(20,6),
    payment_date   date,
    record_date    date,
    -- NULLS NOT DISTINCT is load-bearing (PG15+). Splits carry amount = NULL, and
    -- under the default NULLS DISTINCT every re-ingest would insert a fresh split row
    -- because NULL never conflicts with NULL. Ingestion must be idempotent.
    UNIQUE NULLS NOT DISTINCT (security_id, action_type, effective_date, amount),
    CONSTRAINT ca_type CHECK (action_type IN ('split','dividend'))
);

-- Output of the reconciliation job. One row per security per run, so a
-- classification change over time is visible rather than overwritten.
CREATE TABLE adjustment_classification (
    id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    security_id            uuid NOT NULL REFERENCES security(id) ON DELETE CASCADE,
    basis                  text NOT NULL,
    confidence             text NOT NULL,
    events_used            integer NOT NULL DEFAULT 0,
    mean_dividend_yield    numeric(12,8),
    observed_shift         numeric(12,8),
    z_if_price_return      numeric(10,4),
    z_if_total_return      numeric(10,4),
    annual_yield_impact    numeric(12,8),
    notes                  text[],
    engine_version         text NOT NULL,
    computed_at            timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ac_basis CHECK (basis IN ('price_return','total_return','unknown')),
    CONSTRAINT ac_conf  CHECK (confidence IN ('high','moderate','low','none'))
);

CREATE INDEX adj_class_security_idx ON adjustment_classification(security_id, computed_at DESC);

CREATE TABLE etf_holding (
    etf_security_id uuid NOT NULL REFERENCES security(id) ON DELETE CASCADE,
    as_of           date NOT NULL,
    constituent_ticker text NOT NULL,
    constituent_security_id uuid REFERENCES security(id),
    weight          numeric(12,8),
    shares          numeric(24,2),
    sector_raw      text,
    PRIMARY KEY (etf_security_id, as_of, constituent_ticker)
);

-- Finding 04: holdings are truncated to ~250 rows with no pagination, so weights do
-- not sum to 1. The residual is stored and must be surfaced, never hidden.
CREATE TABLE etf_holding_summary (
    etf_security_id  uuid NOT NULL REFERENCES security(id) ON DELETE CASCADE,
    as_of            date NOT NULL,
    disclosed_count  integer NOT NULL,
    reported_count   integer,
    disclosed_weight numeric(12,8) NOT NULL,
    residual_weight  numeric(12,8) NOT NULL,
    PRIMARY KEY (etf_security_id, as_of)
);

CREATE TABLE risk_free_rate (
    day        date NOT NULL,
    tenor      text NOT NULL,
    annual_rate numeric(12,8) NOT NULL,
    source     text NOT NULL DEFAULT 'unusual_whales',
    -- Vendor granularity is monthly; 'step' records how we spread it across days.
    interpolation text NOT NULL DEFAULT 'step',
    PRIMARY KEY (day, tenor)
);

CREATE TABLE volatility_stat (
    security_id            uuid NOT NULL REFERENCES security(id) ON DELETE CASCADE,
    day                    date NOT NULL,
    implied_volatility     numeric(12,6),
    realized_volatility    numeric(12,6),
    iv_rank                numeric(10,4),
    implied_move           numeric(12,6),
    variance_risk_premium  numeric(12,6),
    PRIMARY KEY (security_id, day)
);

-- The data-quality surface. Given finding 02 this is a product feature, not a log.
CREATE TABLE data_quality_flag (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    security_id uuid REFERENCES security(id) ON DELETE CASCADE,
    day_from    date,
    day_to      date,
    issue       text NOT NULL,
    severity    text NOT NULL DEFAULT 'info',
    detail      jsonb,
    detected_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz,
    CONSTRAINT dq_severity CHECK (severity IN ('info','warning','critical'))
);

CREATE INDEX dq_open_idx ON data_quality_flag(security_id) WHERE resolved_at IS NULL;

-- ============================================================ portfolios

CREATE TABLE portfolio (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id             uuid NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    client_id           uuid REFERENCES client(id) ON DELETE SET NULL,
    household_id        uuid REFERENCES household(id) ON DELETE SET NULL,
    name                text NOT NULL,
    description         text,

    -- Model portfolios carry target weights; actual portfolios carry quantities.
    construction_mode   text NOT NULL DEFAULT 'weight_model',

    -- A model portfolio has no return series until this is known: holding weights
    -- constant vs letting them drift changes 10-year results by percentage points.
    rebalance_policy    text NOT NULL DEFAULT 'quarterly',
    rebalance_threshold_bps integer,

    base_currency       char(3) NOT NULL DEFAULT 'USD',

    -- Simulated results must never be presentable as a track record.
    basis               text NOT NULL DEFAULT 'simulated',

    benchmark_id        uuid,
    tags                text[] NOT NULL DEFAULT '{}',
    is_archived         boolean NOT NULL DEFAULT false,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT pf_mode CHECK (construction_mode IN ('weight_model','position_actual')),
    CONSTRAINT pf_rebalance CHECK (rebalance_policy IN
        ('none','monthly','quarterly','annual','threshold')),
    CONSTRAINT pf_basis CHECK (basis IN ('simulated','actual'))
);

CREATE INDEX portfolio_user_idx ON portfolio(user_id) WHERE is_archived = false;

CREATE TABLE portfolio_version (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    portfolio_id uuid NOT NULL REFERENCES portfolio(id) ON DELETE CASCADE,
    version_no   integer NOT NULL,
    label        text,
    note         text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    created_by   uuid REFERENCES app_user(id),
    is_current   boolean NOT NULL DEFAULT true,
    UNIQUE (portfolio_id, version_no)
);

CREATE UNIQUE INDEX portfolio_one_current_idx
    ON portfolio_version(portfolio_id) WHERE is_current;

CREATE TABLE position (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    portfolio_version_id uuid NOT NULL REFERENCES portfolio_version(id) ON DELETE CASCADE,
    security_id          uuid NOT NULL REFERENCES security(id),

    target_weight        numeric(12,8),          -- weight_model
    quantity             numeric(24,8),          -- position_actual
    cost_basis_per_share numeric(20,6),
    entry_date           date,

    side                 text NOT NULL DEFAULT 'long',
    asset_class_override text,
    notes                text,

    UNIQUE (portfolio_version_id, security_id, side),
    CONSTRAINT pos_side CHECK (side IN ('long','short')),
    -- One of the two construction modes must be populated.
    CONSTRAINT pos_has_size CHECK (target_weight IS NOT NULL OR quantity IS NOT NULL)
);

-- `amount_unit` says what `amount` IS. A share-quantity book states its cash as a
-- currency amount; a weight model states it as a fraction of the book, because a
-- model has no net asset value to express dollars against. The two are not separable
-- by inspection -- 0.10 is a plausible 10% and a plausible ten cents -- and the unit
-- cannot be derived from `construction_mode`, which lives on `portfolio` and governs
-- every version at once. So it is stored beside the amount and read back verbatim.
--
-- NO DEFAULT, deliberately, and this matches the post-019 steady state rather than
-- 019's intermediate one. Migration 019 adds the column WITH a `'currency'` default
-- purely so the DDL backfills existing rows without an UPDATE that FORCE row-level
-- security would silently scope to one tenant, and then drops it. A default here
-- would be a silent fallback: an INSERT that forgets the unit should fail rather
-- than quietly claim dollars, which is the entire point of having the column.
CREATE TABLE cash_position (
    portfolio_version_id uuid NOT NULL REFERENCES portfolio_version(id) ON DELETE CASCADE,
    currency             char(3) NOT NULL DEFAULT 'USD',
    amount               numeric(28,8) NOT NULL DEFAULT 0,
    amount_unit          text NOT NULL,
    yield_assumption     numeric(10,6),
    PRIMARY KEY (portfolio_version_id, currency),
    CONSTRAINT cp_amount_unit CHECK (amount_unit IN ('weight', 'currency'))
);

CREATE TABLE transaction (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    portfolio_id uuid NOT NULL REFERENCES portfolio(id) ON DELETE CASCADE,
    security_id  uuid REFERENCES security(id),
    trade_date   date NOT NULL,
    settle_date  date,
    txn_type     text NOT NULL,
    quantity     numeric(24,8),
    price        numeric(20,6),
    amount       numeric(24,4),
    fx_rate      numeric(18,8),
    CONSTRAINT txn_type_chk CHECK (txn_type IN
        ('buy','sell','dividend','split','fee','deposit','withdrawal'))
);

CREATE INDEX transaction_portfolio_idx ON transaction(portfolio_id, trade_date);

CREATE TABLE tax_lot (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    position_id  uuid NOT NULL REFERENCES position(id) ON DELETE CASCADE,
    open_date    date NOT NULL,
    quantity     numeric(24,8) NOT NULL,
    cost_basis   numeric(20,6) NOT NULL,
    is_long_term boolean NOT NULL DEFAULT false
);

-- ============================================================ benchmarks

CREATE TABLE benchmark (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id          uuid REFERENCES app_user(id) ON DELETE CASCADE,
    name             text NOT NULL,
    kind             text NOT NULL DEFAULT 'single',
    -- Index symbols are unavailable (finding: VIX/SPX rejected), so benchmarks are
    -- ETF proxies. Tracking error vs the official index must be disclosed.
    is_proxy         boolean NOT NULL DEFAULT true,
    proxy_note       text,
    rebalance_policy text NOT NULL DEFAULT 'quarterly',
    is_system        boolean NOT NULL DEFAULT false,
    CONSTRAINT bm_kind CHECK (kind IN ('single','blend','custom'))
);

CREATE TABLE benchmark_component (
    benchmark_id uuid NOT NULL REFERENCES benchmark(id) ON DELETE CASCADE,
    security_id  uuid NOT NULL REFERENCES security(id),
    weight       numeric(12,8) NOT NULL,
    PRIMARY KEY (benchmark_id, security_id)
);

-- ============================================================ analytics

CREATE TABLE comparison (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id            uuid NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    name               text NOT NULL,
    window_spec        text NOT NULL DEFAULT 'max',
    return_basis       text NOT NULL DEFAULT 'total_return',
    rebalance_override text,
    created_at         timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE comparison_subject (
    comparison_id uuid NOT NULL REFERENCES comparison(id) ON DELETE CASCADE,
    ordinal       integer NOT NULL,
    subject_type  text NOT NULL,
    subject_id    uuid NOT NULL,
    PRIMARY KEY (comparison_id, ordinal),
    CONSTRAINT cs_type CHECK (subject_type IN
        ('portfolio_version','benchmark','institution_13f'))
);

-- Cache and reproducibility record. config_hash covers window + conventions +
-- rebalance policy; engine_version invalidates on any math change.
CREATE TABLE analysis_run (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    subject_type   text NOT NULL,
    subject_id     uuid NOT NULL,
    as_of          date NOT NULL,
    window_spec    text NOT NULL,
    config_hash    text NOT NULL,
    engine_version text NOT NULL,
    results        jsonb NOT NULL,
    computed_at    timestamptz NOT NULL DEFAULT now(),
    compute_ms     integer,
    UNIQUE (subject_type, subject_id, as_of, config_hash, engine_version)
);

CREATE TABLE scenario (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id    uuid REFERENCES app_user(id) ON DELETE CASCADE,
    name       text NOT NULL,
    kind       text NOT NULL,
    definition jsonb NOT NULL,
    is_system  boolean NOT NULL DEFAULT false,
    CONSTRAINT sc_kind CHECK (kind IN
        ('historical','factor_shock','custom_shock','vol_regime','rate_shock'))
);

CREATE TABLE alert_rule (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id      uuid NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    subject_type text NOT NULL,
    subject_id   uuid NOT NULL,
    kind         text NOT NULL,
    params       jsonb NOT NULL,
    is_active    boolean NOT NULL DEFAULT true,
    CONSTRAINT al_kind CHECK (kind IN
        ('drift','risk_threshold','concentration','drawdown'))
);

CREATE TABLE report (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id           uuid NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    client_id         uuid REFERENCES client(id) ON DELETE SET NULL,
    kind              text NOT NULL,
    -- Immutable snapshot: a delivered proposal must not change when a portfolio does.
    immutable_payload jsonb NOT NULL,
    rendered_uri      text,
    created_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT rp_kind CHECK (kind IN ('proposal','snapshot'))
);

COMMIT;
