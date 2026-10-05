-- RC16.1.4B: a stored cash amount says what unit it is in.
--
-- WHAT THIS FIXES. `cash_position.amount` is about to carry two different
-- quantities. A share-quantity book states its cash as a CURRENCY amount --
-- that is all the column has ever held. A weight model states it as a WEIGHT,
-- a fraction of the book, because a model has no net asset value to express
-- dollars against.
--
-- Those two are not separable by looking at the number. `0.10` is a plausible
-- 10% and a plausible ten cents. `10000` is a plausible ten thousand dollars
-- and must never be read as 1,000,000%. Any rule of the shape
-- "amount <= 1 therefore a weight" is a guess, and it guesses wrong on the
-- first book that holds fifty cents of cash.
--
-- WHY NOT INFER IT FROM `construction_mode`. That was the first design and it
-- is unsafe for a reason that has nothing to do with the arithmetic:
-- `construction_mode` lives on `portfolio` and `update_portfolio_meta` rewrites
-- it for the WHOLE portfolio, which means for every version at once. Inferring
-- the unit from it would let a manager change a book's sizing today and thereby
-- change what a version written last March MEANS -- a $10,000 cash balance
-- reading back as a 1,000,000% weight, or a 10% weight reading back as ten
-- cents. `portfolio_version` exists precisely so that a stored version keeps
-- saying what it said, and a derived unit would break that for cash alone.
--
-- So the unit is written beside the amount by whoever wrote the amount, and is
-- read back verbatim. After this migration, changing a portfolio's construction
-- mode cannot change the meaning of any stored cash figure.

-- WHY THE PRECISION MOVES. `amount` was `numeric(24,4)`: four fractional digits,
-- which is right for a currency amount and wrong for a weight. `position.target_weight`
-- is `numeric(12,8)`, so a security weight keeps eight. Stored at four, a cash weight
-- of 0.12345678 comes back as 0.1235 -- a silent round trip to 12.35% from the 12.345678%
-- somebody typed. The error is under `WEIGHT_TOLERANCE`, so nothing would have failed;
-- the figure would simply have changed on its own, which is the quieter problem.
--
-- `numeric(28,8)` rather than `numeric(24,8)`: precision counts TOTAL digits, so 24,8
-- would leave 16 integer digits where 24,4 had 20. Going to 28 buys the four fractional
-- digits without taking anything from the currency side, so no existing amount can
-- overflow. Widening a numeric is also metadata-only in Postgres -- no table rewrite.
--
-- Done here rather than in a migration 020 because 019 has not been applied anywhere.
ALTER TABLE cash_position
    ALTER COLUMN amount TYPE numeric(28,8);

ALTER TABLE cash_position
    ADD COLUMN IF NOT EXISTS amount_unit text NOT NULL DEFAULT 'currency';

-- WHY THE BACKFILL IS A COLUMN DEFAULT AND NOT AN `UPDATE`, and this is the
-- trap migration 018 documented one table over. `cash_position` is
-- `FORCE ROW LEVEL SECURITY`, and FORCE binds the table owner too. `jobs.migrate`
-- runs every file on one connection on which migration 004 has already set
-- `ramos.tenant_id` to the bootstrap workspace -- so a bare
-- `UPDATE cash_position SET amount_unit = 'currency'` would succeed for
-- bootstrap, silently skip every other workspace, and report success. On a
-- single-workspace development database it would look perfectly correct.
--
-- `ADD COLUMN ... DEFAULT` is DDL. It fills every existing row regardless of
-- any row-level policy, so there is no tenant loop to get wrong and no row that
-- can be missed.

-- WHY THE BACKFILL VALUE IS `currency`, and why this is deterministic rather
-- than a guess about the data. It is provable from the code that wrote the
-- rows: `db.portfolios.save_version` was the ONLY statement in the entire
-- codebase that ever inserted into `cash_position`, and it wrote
-- `PortfolioDraft.cash` -- which is a currency amount, added directly to market
-- value by `portfolio.weights.portfolio_value`. No path has ever written a
-- weight into this column, because until this release no weight existed to
-- write. Every pre-019 row is therefore a currency amount, and the backfill
-- states a fact about the writer rather than an inference from the magnitude.

-- The default is then dropped, so it cannot become a silent fallback. An INSERT
-- that forgets the unit should fail loudly rather than quietly claim dollars:
-- the whole point of the column is that the unit is stated, and a default is a
-- way of not stating it.
ALTER TABLE cash_position ALTER COLUMN amount_unit DROP DEFAULT;

-- The vocabulary is closed, in the database rather than only in Python, so a
-- statement written elsewhere cannot introduce a third unit nobody reads.
ALTER TABLE cash_position DROP CONSTRAINT IF EXISTS cp_amount_unit;
ALTER TABLE cash_position
    ADD CONSTRAINT cp_amount_unit CHECK (amount_unit IN ('weight', 'currency'));

COMMENT ON COLUMN cash_position.amount_unit IS
    'Unit of `amount`: ''weight'' (fraction of the book, weight models) or '
    '''currency'' (an amount in `currency`, share-quantity books). Persisted, '
    'never inferred -- `construction_mode` is portfolio-wide and mutable, so it '
    'cannot be used to interpret a version-local stored figure.';
