-- ---------------------------------------------------------------------------
-- Layout v4: Bloomberg ETF reference data, holdings and exposures.
--
-- Four changes, and the first thing to say is what is NOT here: no new holdings
-- table. `etf_holding` is already keyed `(etf_security_id, as_of,
-- constituent_ticker)` and `upsert_etf_holdings` already deletes only the
-- as-of it is replacing, so point-in-time accumulation has worked since Phase
-- 0 -- SPY carries fourteen distinct snapshots in the development database
-- today. A parallel `etf_holding_history` would be a second vocabulary for one
-- fact, and the two would disagree the first time one writer was missed.
--
-- What `etf_holding` lacks is not history. It lacks the columns to say *what a
-- constituent is* when the constituent is not a share -- a Treasury bill has a
-- maturity and no sector, a cash line has neither -- and it lacks any record of
-- which vendor supplied the row. Both are added here.
--
-- 1. `etf_holding`   - instrument identity, classification, provenance.
-- 2. `etf_holding_summary` - provenance, alongside the residual it already has.
-- 3. `security_fund_profile` - one row per fund, Bloomberg's own reference data.
-- 4. `security_portfolio_role` - the PM's product label. TENANT-SCOPED.
--
-- WHY (4) IS TENANT-SCOPED AND (3) IS NOT.
--
--   A fund's expense ratio is a fact about the fund. "EGGQ is our High Growth
--   sleeve" is a fact about a firm's product line, and a second firm holding
--   the same ETF may label it differently or not at all. Shared reference data
--   is the right home for the first and would leak the second between
--   workspaces. So `security_fund_profile` sits beside `etf_holding` and
--   `price_bar` with no policy, and `security_portfolio_role` carries FORCE
--   row-level security keyed on `ramos.tenant_id` like every other
--   tenant-owned table.
--
-- WHY THE CLASSIFICATION REPAIR IS A PREDICATE AND NOT A TICKER LIST.
--
--   `pipeline.onboard` mapped an ABSENT vendor `issue_type` to 'equity'
--   through `ASSET_TYPE.get(x or "", "equity")`. That default is the defect,
--   and `issue_type IS NULL AND asset_type = 'equity'` is its exact signature:
--   every security the vendor *did* classify carries the word it answered
--   with. Measured on the development database, the predicate selects three
--   rows and the census behind it is unambiguous -- 22 'Common Stock' and 13
--   'ETF' rows are untouched because they have an issue_type.
--
--   So the repair names no ticker. It moves the rows the silent default
--   fabricated a type for back to 'other', which is what they were always
--   entitled to be, and leaves them for authoritative enrichment to decide.
--   `asset_type = 'other'` is already permitted by `sec_asset_type`.
--
--   It is deliberately NOT 'etf'. Bloomberg says these three are funds and
--   Bloomberg is right, but this migration has not read Bloomberg -- it would
--   be substituting a second guess for the first, and a confident wrong value
--   is the thing being removed. 'other' is the honest state, and it is also
--   what puts them in the fund-candidate set the v4 workbook is built from.
-- ---------------------------------------------------------------------------

BEGIN;

-- --------------------------------------------------------------- 1. holdings

ALTER TABLE etf_holding
    ADD COLUMN IF NOT EXISTS constituent_id_bb   text,
    ADD COLUMN IF NOT EXISTS constituent_name    text,
    ADD COLUMN IF NOT EXISTS position            numeric(28,4),
    ADD COLUMN IF NOT EXISTS market_value        numeric(28,4),
    ADD COLUMN IF NOT EXISTS asset_class         text,
    ADD COLUMN IF NOT EXISTS security_type       text,
    ADD COLUMN IF NOT EXISTS security_type2      text,
    ADD COLUMN IF NOT EXISTS gics_sector         text,
    ADD COLUMN IF NOT EXISTS bics_sector         text,
    ADD COLUMN IF NOT EXISTS country             text,
    ADD COLUMN IF NOT EXISTS currency            text,
    ADD COLUMN IF NOT EXISTS maturity_date       date,
    ADD COLUMN IF NOT EXISTS source              text NOT NULL DEFAULT 'unusual_whales',
    ADD COLUMN IF NOT EXISTS imported_at         timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS request_id          text;

-- The vocabulary is closed so a typo cannot become a third spelling of a
-- vendor. `DROP ... IF EXISTS` first: every migration here is re-runnable.
ALTER TABLE etf_holding DROP CONSTRAINT IF EXISTS eh_source;
ALTER TABLE etf_holding ADD  CONSTRAINT eh_source CHECK (
    source IN ('unusual_whales', 'master_bloomberg_enrichment')
);

-- A constituent that is not a security still has a row. `constituent_ticker` is
-- NOT NULL and part of the primary key, so a cash line or a receivable needs a
-- stable synthetic key rather than a null -- see `enrichment.etf.holding_key`.
-- Nothing is relaxed here; the comment records why the key survives contact
-- with a Treasury bill.
COMMENT ON COLUMN etf_holding.constituent_ticker IS
    'Quote-symbology ticker where the constituent has one; otherwise a stable '
    'synthetic key derived from the Bloomberg id or the name. Part of the '
    'primary key, so it is never null.';

COMMENT ON COLUMN etf_holding.weight IS
    'FRACTION of the fund, not a percentage. Bloomberg and Unusual Whales both '
    'publish percent; both ingest paths divide by 100 exactly once.';

CREATE INDEX IF NOT EXISTS etf_holding_as_of_idx
    ON etf_holding (etf_security_id, as_of DESC);

ALTER TABLE etf_holding_summary
    ADD COLUMN IF NOT EXISTS source      text NOT NULL DEFAULT 'unusual_whales',
    ADD COLUMN IF NOT EXISTS imported_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS request_id  text;

ALTER TABLE etf_holding_summary DROP CONSTRAINT IF EXISTS ehs_source;
ALTER TABLE etf_holding_summary ADD  CONSTRAINT ehs_source CHECK (
    source IN ('unusual_whales', 'master_bloomberg_enrichment')
);

-- --------------------------------------------------- 2. the fund's own record
--
-- Shared reference data, exactly like `etf_holding` and `price_bar`: no
-- tenant column and no policy, because a fund's inception date is not any
-- workspace's property.
--
-- `expense_ratio` is deliberately NOT here. `security.expense_ratio` already
-- exists, every consumer already reads it, and a second column holding the
-- same quantity is how a screen and a report come to disagree. What is here is
-- the PROVENANCE of that one value, so a reader can tell a Bloomberg figure
-- from a vendor figure without a second number to compare.
CREATE TABLE IF NOT EXISTS security_fund_profile (
    security_id        uuid PRIMARY KEY REFERENCES security(id) ON DELETE CASCADE,

    id_bb_unique       text,
    id_bb              text,
    bloomberg_name     text,
    security_type      text,
    security_type2     text,
    market_sector      text,
    fund_type          text,
    asset_class_focus  text,
    strategy           text,
    inception_date     date,
    currency           text,
    exchange           text,
    total_assets       numeric(28,2),

    -- Provenance for `security.expense_ratio`, and for this row.
    expense_ratio_source text,
    expense_ratio_field  text,
    expense_ratio_at     timestamptz,

    source             text NOT NULL DEFAULT 'master_bloomberg_enrichment',
    request_id         text,
    imported_at        timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE security_fund_profile DROP CONSTRAINT IF EXISTS sfp_source;
ALTER TABLE security_fund_profile ADD  CONSTRAINT sfp_source CHECK (
    source IN ('unusual_whales', 'master_bloomberg_enrichment')
);

-- ------------------------------------------------- 3. the PM's product label
--
-- NOT an asset type and NOT a sector. 'High Growth' is a name the firm gives a
-- sleeve; `asset_type` says what the instrument is and `sector_canonical` says
-- what its issuer does. Storing the product label in either would make a
-- Bloomberg sector query and a marketing decision the same column, and the
-- first screen to aggregate by sector would report 'High Growth' as an
-- industry.
CREATE TABLE IF NOT EXISTS security_portfolio_role (
    tenant_id   uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
    security_id uuid NOT NULL REFERENCES security(id) ON DELETE CASCADE,
    role        text NOT NULL,
    note        text,
    set_by      uuid REFERENCES app_user(id) ON DELETE SET NULL,
    set_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, security_id)
);

ALTER TABLE security_portfolio_role DROP CONSTRAINT IF EXISTS spr_role_nonempty;
ALTER TABLE security_portfolio_role ADD  CONSTRAINT spr_role_nonempty CHECK (
    length(btrim(role)) > 0 AND length(role) <= 64
);

ALTER TABLE security_portfolio_role ENABLE ROW LEVEL SECURITY;
ALTER TABLE security_portfolio_role FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS security_portfolio_role_tenant ON security_portfolio_role;
CREATE POLICY security_portfolio_role_tenant ON security_portfolio_role
    USING      (tenant_id = ramos_tenant())
    WITH CHECK (tenant_id = ramos_tenant());

-- ------------------------------------------- 4. undo the silent equity default
--
-- See the header. The predicate is the defect's signature, not a ticker list,
-- and it is idempotent: after it runs the selected rows no longer satisfy it.
UPDATE security
   SET asset_type = 'other'
 WHERE issue_type IS NULL
   AND asset_type = 'equity';

COMMIT;
