-- Eight more Bloomberg-backed advisor fields.
--
-- Migration 008 closed `security_enrichment.field` to four values and its
-- comment said adding a field is a migration on purpose. This is that migration.
--
-- WHY THE VOCABULARY GREW
--
-- 008 was written when Ramos had one data domain, and its rule was that nothing
-- Ramos can compute may enter this store -- "a Sharpe ratio, a volatility or a
-- return in this table would be a second opinion about a number the engines
-- already own". Correct then. There are now two domains, deliberately:
--
--   the dashboard        Unusual Whales -> Ramos's own engines -> every screen,
--                        snapshot, report and API response
--
--   the advisor workbook the operator-refreshed Bloomberg master -> the client
--                        Excel deliverable, and nothing else
--
-- The advisor workbook has to reproduce a presentation the firm's clients have
-- received for years, and that presentation is Bloomberg's. The two domains are
-- allowed to disagree; Beta is the clearest case, where the firm's template asks
-- Bloomberg for a raw daily beta against the SPX *index* and Ramos regresses
-- against the benchmark *ETF's* total-return series over the book's own shared
-- calendar. Two correct numbers for two different questions.
--
-- WHAT REPLACED THE OLD GUARANTEE
--
-- A stricter one, enforced in three places rather than asserted in a comment:
--
--   1. No engine may read this table. `tests/test_domain_isolation.py` greps
--      analytics/, risk/, comparison/, scenarios/, alignment/, cockpit/ and
--      db/analytics.py for an enrichment import and fails on the first hit, so a
--      Bloomberg figure cannot reach a dashboard screen.
--   2. Every SQL statement against this table lives in `db/enrichment.py`, which
--      the same test asserts -- so the CHECK below cannot be bypassed by a query
--      written elsewhere.
--   3. `enrichment.Source` still has exactly two members and neither is Ramos, so
--      a Ramos figure has no source to be stored under.
--
-- Nothing about the table's shape changes. `se_value_shape` already requires
-- exactly one typed column, and `value_num numeric(20,6)` already holds a signed
-- float -- so a beta of -0.047 and a Sharpe of -1.07 fit with no DDL beyond the
-- vocabulary. That the store was built general enough for this is why the change
-- is one constraint rather than a table rewrite.

ALTER TABLE security_enrichment DROP CONSTRAINT IF EXISTS se_field;
ALTER TABLE security_enrichment ADD  CONSTRAINT se_field CHECK (
    field IN (
        -- the four original gaps: facts Ramos has no way to know
        'gics_industry',
        'target_12m',
        'next_pay_date',
        'dividend_frequency',
        -- the eight legacy statistical columns, Bloomberg's by decision.
        -- Every name here is also the name of a figure the dashboard computes
        -- independently. That is the point, and `docs/two-analytical-domains.md`
        -- is where it is written down.
        'prior_year_return',
        'ytd_return',
        'beta',
        'sharpe',
        'volatility',
        'r_squared',
        'annual_dividend',
        'dividend_yield'
    ));

-- The precision the eight new fields actually need, checked rather than assumed.
--
-- `value_num` is `numeric(20,6)`. A beta, a Sharpe and an R-squared are O(1) and
-- six decimals is more than the sources carry. A return and a volatility are
-- stored as fractions, so 0.204445 keeps every digit Bloomberg publishes. A
-- per-share dividend is currency. None of the eight can overflow the scale, and
-- `se_num_finite` already refuses NaN.
--
-- What is worth stating: nothing here bounds a value's *sign*. A hedge's beta is
-- negative, a bad year's return is negative, and a Sharpe below zero is the
-- ordinary reading for an asset that underperformed cash. The bounds that do
-- exist -- volatility at or above zero, R-squared within [0, 1] -- live in
-- `enrichment.types._NUMBER_BOUNDS` beside the field that needs them, because
-- the reason differs per field and a CHECK cannot say why.
