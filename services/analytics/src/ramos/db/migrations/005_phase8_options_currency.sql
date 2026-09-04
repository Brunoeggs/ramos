-- Phase 8, part two: option contracts, option positions, and currency.
--
-- Two features, one migration, because they share a shape: both add data the
-- system has never held, and both must be impossible to confuse with the data it
-- already has.
--
-- OPTIONS live in their own tables rather than in `position`. That is a deliberate
-- refusal to reuse the equity path. `position` is consumed by Phase 2's return
-- series and Phase 4's covariance, both of which multiply a quantity by a price
-- and treat the result as linear in the underlying — exactly right for a share and
-- wrong for a contract in two separate ways: by a factor of the multiplier, and by
-- the whole of the convexity a linear model has no term for. Writing an option
-- into `position` would make every Phase 2-7 number quietly wrong for that
-- portfolio. Keeping them apart means the option screens are additive and the
-- existing engines are untouched, which is also what §91's regression requirement
-- asks for.
--
-- CURRENCY adds an FX rate table with an explicit, single quote direction, and
-- makes each portfolio's base currency a real column rather than an implied USD.
-- The `security.currency` column has existed since Phase 0 and has never been
-- written by anything; this migration does not pretend otherwise — it backfills it
-- to 'USD' deliberately, so that "USD" means "recorded as USD" rather than
-- "nobody said".
--
-- Safe to re-run.

BEGIN;

-- ============================================================ option contracts

-- Identity is the OCC symbol: root + YYMMDD + C/P + strike in thousandths. Strike
-- and expiry alone do not identify a contract — an adjusted contract after a split
-- shares both with the standard one and differs in multiplier and deliverable.
CREATE TABLE IF NOT EXISTS option_contract (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    symbol      text        NOT NULL UNIQUE,
    underlying  text        NOT NULL,
    expiry      date        NOT NULL,
    strike      numeric(18,6) NOT NULL CHECK (strike > 0 AND strike <> 'NaN'::numeric),
    right_kind  text        NOT NULL,
    -- Not a constant. An adjusted contract carries something other than 100, and
    -- a hard-coded hundred in the arithmetic is the classic hundredfold error.
    multiplier  numeric(12,4) NOT NULL DEFAULT 100,
    created_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT oc_right CHECK (right_kind IN ('call','put'))
);

CREATE INDEX IF NOT EXISTS oc_underlying_idx ON option_contract (underlying, expiry, strike);

-- One quote and one Greek set per contract per day.
--
-- `greek_source` separates what the vendor published from anything computed here,
-- so the two can never be added together without the difference being visible
-- (§57). Nothing in this build computes a Greek — every row is 'vendor' — and the
-- column exists so that the day one is computed, it arrives distinguishable rather
-- than mixed in.
--
-- Every Greek column is NULLABLE and stays NULL when the vendor omits it. A zero
-- would be a claim about the position; a NULL is the absence of one.
CREATE TABLE IF NOT EXISTS option_quote (
    contract_id        uuid NOT NULL REFERENCES option_contract(id) ON DELETE CASCADE,
    as_of              date NOT NULL,
    bid                numeric(18,6),
    ask                numeric(18,6),
    mark               numeric(18,6),
    last_price         numeric(18,6),
    implied_volatility numeric(18,10),
    delta              numeric(18,10),
    gamma              numeric(18,10),
    theta              numeric(18,10),
    vega               numeric(18,10),
    rho                numeric(18,10),
    open_interest      bigint,
    volume             bigint,
    underlying_price   numeric(18,6),
    greek_source       text        NOT NULL DEFAULT 'vendor',
    source             text        NOT NULL DEFAULT 'unusual_whales',
    fetched_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (contract_id, as_of),
    CONSTRAINT oq_source CHECK (greek_source IN ('vendor','computed'))
);

CREATE INDEX IF NOT EXISTS oq_asof_idx ON option_quote (as_of DESC);

-- A held contract. Signed: a written option is a negative number of contracts, and
-- every figure derived from it inherits that sign.
CREATE TABLE IF NOT EXISTS option_position (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE
                      DEFAULT ramos_tenant(),
    portfolio_id uuid NOT NULL REFERENCES portfolio(id) ON DELETE CASCADE,
    contract_id  uuid NOT NULL REFERENCES option_contract(id) ON DELETE CASCADE,
    contracts    numeric(18,6) NOT NULL,
    opened_on    date,
    cost_basis   numeric(18,6),
    note         text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    -- A holding of zero contracts is not a holding, and neither is a holding of
    -- NaN. The second clause is not redundant: Postgres orders NaN above every
    -- number, so `NaN <> 0` is true and `contracts <> 0` alone accepts it.
    CONSTRAINT op_nonzero CHECK (contracts <> 0 AND contracts <> 'NaN'::numeric),
    CONSTRAINT op_unique  UNIQUE (portfolio_id, contract_id)
);

CREATE INDEX IF NOT EXISTS op_portfolio_idx ON option_position (tenant_id, portfolio_id);

ALTER TABLE option_position ENABLE ROW LEVEL SECURITY;
ALTER TABLE option_position FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON option_position;
CREATE POLICY tenant_isolation ON option_position
    USING (tenant_id = ramos_tenant())
    WITH CHECK (tenant_id = ramos_tenant());

-- `option_contract` and `option_quote` are reference data, like `security` and
-- `price_bar`: the contract SPY260819P00769000 is the same contract for everybody
-- and carries nothing about who holds it. No tenant column and no policy, for the
-- same reason `price_bar` has none.

-- ============================================================ currency

-- One canonical direction, chosen here and stated everywhere:
--
--     rate = units of `quote_currency` per ONE unit of `base_currency`
--
-- So (base EUR, quote USD, rate 1.09) means one euro buys 1.09 dollars. To convert
-- an amount in EUR into USD, multiply. To go the other way, divide — there is no
-- second row for the inverse, because two rows that should be reciprocals are two
-- rows that can disagree.
--
-- Every consumer reads this convention from `ramos.fx.types.QUOTE_CONVENTION`
-- rather than deciding for itself. An inverted rate is the single most damaging
-- error available here: it produces a number of plausible magnitude, in the right
-- currency, and wrong.
CREATE TABLE IF NOT EXISTS fx_rate (
    base_currency  char(3)     NOT NULL,
    quote_currency char(3)     NOT NULL,
    day            date        NOT NULL,
    -- The second clause is not redundant: Postgres ranks NaN above every number,
    -- so `rate > 0` alone is satisfied by a NaN. And `rate = rate` would not help
    -- either, because Postgres also treats NaN as equal to itself.
    rate           numeric(20,10) NOT NULL CHECK (rate > 0 AND rate <> 'NaN'::numeric),
    source         text        NOT NULL DEFAULT 'manual',
    fetched_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (base_currency, quote_currency, day),
    -- A "rate" from a currency to itself is not data; it is the identity, and it
    -- belongs in code where it cannot be entered wrongly.
    CONSTRAINT fx_distinct CHECK (base_currency <> quote_currency)
);

CREATE INDEX IF NOT EXISTS fx_pair_day_idx ON fx_rate (base_currency, quote_currency, day DESC);

-- The base currency of a portfolio becomes explicit rather than assumed. The
-- column has existed since Phase 0 with a default of 'USD' and has only ever been
-- a label; this makes every existing row state it, so that from here on 'USD'
-- means somebody recorded USD.
UPDATE portfolio SET base_currency = 'USD'
 WHERE base_currency IS NULL OR btrim(base_currency) = '';

ALTER TABLE portfolio ALTER COLUMN base_currency SET NOT NULL;
ALTER TABLE portfolio ALTER COLUMN base_currency SET DEFAULT 'USD';

-- Likewise the trading currency of a security. `upsert_security` has never written
-- this column, so every row carries the schema default and nothing distinguishes
-- "a US listing" from "nobody asked". Backfilled explicitly, and the ingest now
-- sets it.
UPDATE security SET currency = 'USD'
 WHERE currency IS NULL OR btrim(currency) = '';

ALTER TABLE security ALTER COLUMN currency SET NOT NULL;

-- Which currency a price is quoted in, recorded on the bar rather than inferred
-- from the security. A security's listing currency can be corrected; the prices
-- already stored were in whatever currency they were fetched in, and re-reading
-- that from the security row afterwards would silently reinterpret history.
ALTER TABLE price_bar
    ADD COLUMN IF NOT EXISTS currency char(3);

UPDATE price_bar SET currency = 'USD' WHERE currency IS NULL;
ALTER TABLE price_bar ALTER COLUMN currency SET NOT NULL;
ALTER TABLE price_bar ALTER COLUMN currency SET DEFAULT 'USD';

-- ============================================ NaN is not a number, to Postgres
--
-- Postgres orders NaN **above** every ordinary number — a documented, deliberate
-- departure from IEEE-754 so that `numeric` has a total order. The consequence is
-- that `CHECK (rate > 0)` is *satisfied* by a NaN rate, and `CHECK (contracts <> 0)`
-- by a NaN quantity. Both constraints looked like they excluded a NaN and neither
-- did.
--
-- The IEEE trick does not transfer: in Postgres `NaN = NaN` is **true**, precisely
-- because the total order requires it. So `x = x` is not a NaN test here and the
-- first attempt at this constraint did nothing. The test that works is an explicit
-- `x <> 'NaN'`, which is false for NaN and true for every real number.
--
-- Re-added here rather than only written into the CREATE TABLE above, so a database
-- created before this clause existed converges on the next run.
DO $$
BEGIN
    ALTER TABLE fx_rate DROP CONSTRAINT IF EXISTS fx_rate_rate_check;
    ALTER TABLE fx_rate ADD  CONSTRAINT fx_rate_rate_check
        CHECK (rate > 0 AND rate <> 'NaN'::numeric);

    ALTER TABLE option_position DROP CONSTRAINT IF EXISTS op_nonzero;
    ALTER TABLE option_position ADD  CONSTRAINT op_nonzero
        CHECK (contracts <> 0 AND contracts <> 'NaN'::numeric);

    ALTER TABLE option_contract DROP CONSTRAINT IF EXISTS option_contract_strike_check;
    ALTER TABLE option_contract ADD  CONSTRAINT option_contract_strike_check
        CHECK (strike > 0 AND strike <> 'NaN'::numeric);
END $$;

COMMIT;
