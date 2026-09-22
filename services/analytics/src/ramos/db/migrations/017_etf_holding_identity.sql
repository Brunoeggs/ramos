-- 017: a fund constituent's PERSISTENCE IDENTITY, separate from its ticker.
--
-- WHY THIS EXISTS. `etf_holding` was keyed `(etf_security_id, as_of,
-- constituent_ticker)` and `constituent_ticker` carried two jobs that are not
-- the same job: what the instrument IS, and what makes the row unique. A fund
-- holding several economically distinct lines against one ticker -- a cash
-- balance, a margin liability and a receivable, all `USD` -- therefore
-- collapsed onto one row under `ON CONFLICT DO UPDATE`, last write surviving.
--
-- Measured in production on EGGQ under RC8: fifty rows parsed from the
-- Bloomberg workbook, thirty-nine stored. The eleven destroyed rows summed to
-- **-0.00108317**, which is why the survivors added to more than the book did.
-- EGGS lost two of thirty-three and EGGY seven of forty-nine.
--
-- The rows already destroyed are NOT recoverable from this table, and this
-- migration does not pretend otherwise: it adds no data and repairs no
-- snapshot. Recovery is a re-import from the authoritative Bloomberg workbook.
--
-- WHAT IT DOES NOT DO. `constituent_ticker` keeps exactly the values it holds
-- today -- the quote-symbology ticker, or `holding_key`'s synthetic fallback
-- for a cash line. It is what every reader displays and what the security
-- master resolves against, and none of that moves. The new column is an
-- implementation detail of this table and is never shown to anybody.

BEGIN;

ALTER TABLE etf_holding
    ADD COLUMN IF NOT EXISTS holding_uid text;

-- Existing rows are unique on `constituent_ticker` by construction -- it WAS
-- the key -- so seeding the identity from it is exact rather than a guess, and
-- every stored snapshot keeps the identity it already had.
UPDATE etf_holding SET holding_uid = constituent_ticker WHERE holding_uid IS NULL;

ALTER TABLE etf_holding ALTER COLUMN holding_uid SET NOT NULL;

-- `source` joins the key as well, and that is not scope creep: both DELETE
-- predicates in `db/risk.py` are already source-aware on the Bloomberg side,
-- while the key was not -- so the table could not hold a vendor row and a
-- Bloomberg row for one ticker on one date, which is the collision migration
-- 016's own comments describe. The key now says what the writers already
-- assume.
--
-- NOTE, and it is deliberate: `etf_holding_summary` is still keyed
-- `(etf_security_id, as_of)` with no `source`. That asymmetry is real and is
-- left standing here, because closing it decides how two sources' summaries
-- coexist and that is a separate change with its own reasoning.
ALTER TABLE etf_holding DROP CONSTRAINT IF EXISTS etf_holding_pkey;
ALTER TABLE etf_holding
    ADD CONSTRAINT etf_holding_pkey
    PRIMARY KEY (etf_security_id, as_of, source, holding_uid);

COMMENT ON COLUMN etf_holding.holding_uid IS
    'PERSISTENCE IDENTITY, not an economic one. Equal to constituent_ticker '
    'for every row that is unique within its snapshot; qualified with the '
    'Bloomberg id, the name or the row position for the lines that are not. '
    'Never displayed and never resolved against the security master -- '
    'constituent_ticker is what carries meaning about the instrument.';

COMMENT ON COLUMN etf_holding.constituent_ticker IS
    'Quote-symbology ticker where the constituent has one; otherwise a stable '
    'synthetic key derived from the Bloomberg id or the name. NO LONGER part '
    'of the primary key, and it may now repeat within one snapshot: a fund '
    'genuinely holds several distinct USD lines. Uniqueness is holding_uid.';

COMMIT;
