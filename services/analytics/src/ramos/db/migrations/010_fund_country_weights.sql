-- 010  A fund's own published country weights.
--
-- Regional exposure has reported its own absence since Phase 0, and the reason was
-- never one gap. `security.country` had a column and no writer, which is now fixed
-- from the vendor's company profile -- but a company profile is the wrong question
-- for a fund. A fund has no country of incorporation worth reporting; what it has
-- is a published breakdown of where its holdings sit, and that is a different
-- shape of fact needing a different table.
--
-- The vendor answers it at `/api/etfs/{t}/weights`. Two things about what comes
-- back shaped this table:
--
--   * The array mixes aggregates and placeholders in with real countries -- `Other`,
--     `Cash`, `N/A` -- so it does not always sum to one. Measured: SPY 100.26%,
--     IWM 99.71%, QQQ 104.12%, NVDY 103.18%.
--   * Which of those are usable is a policy question, and policy belongs in code
--     where it can be read and tested.
--
-- So this table stores the rows **as published**, placeholders included, and
-- `marketdata.geography` decides at read time what counts as a breakdown. Storing a
-- filtered or renormalised version would bake today's judgement into the data and
-- leave no way to see what the vendor actually said.
--
-- No summary/residual row, unlike `etf_holding_summary`. There the residual is
-- something Ramos must compute, because the vendor truncates the constituent list
-- at 250 rows and the shortfall is invisible. Here the fund states its own
-- unplaced weight in the array, so a second copy of it could only disagree.

CREATE TABLE IF NOT EXISTS etf_country_weight (
    etf_security_id uuid NOT NULL REFERENCES security(id) ON DELETE CASCADE,
    as_of           date NOT NULL,
    -- As published, before aliasing. `marketdata.geography.canonical_country`
    -- maps this onto one vocabulary at read time; keeping the raw value means a
    -- new alias never requires a re-fetch, and an unaliased country is still
    -- reportable under the name it arrived with.
    country         text NOT NULL,
    weight          numeric(12,8) NOT NULL,
    PRIMARY KEY (etf_security_id, as_of, country)
);

CREATE INDEX IF NOT EXISTS etf_country_weight_asof_idx
    ON etf_country_weight (etf_security_id, as_of DESC);

-- Reference data about a security, exactly like `etf_holding` and `price_bar`:
-- shared by every workspace, no tenant column, and therefore no row-level policy.
-- Where a fund holds its assets is a fact about the fund, not about who owns it.
