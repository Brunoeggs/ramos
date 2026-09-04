-- Phase 9: a lifecycle for a model, and nothing else.
--
-- The Phase 9 information architecture presents portfolios as "models" and offers
-- two states at the top of the list: Active and Drafts. Before writing this, the
-- domain was inspected for a state that already meant "draft". There was none.
-- `PortfolioDraft` in `ramos/portfolio/types.py` is a transient in-memory
-- validation object that is never persisted; the only persisted lifecycle column
-- on `portfolio` was `is_archived`. Deriving "draft" from version count, holding
-- count or validity would have been an invention dressed as a reading of the data,
-- so a real column is added instead.
--
-- WHY NOT REUSE is_archived. Archived answers "is this retired". Draft answers "is
-- this in use yet". A model can be a retired draft, and collapsing the two into one
-- flag would make that unrepresentable. They stay orthogonal: `status` is the
-- lifecycle axis, `is_archived` is the retirement axis, and the Models screen shows
-- Active and Drafts as tabs while archived stays behind the filter it has always
-- had rather than becoming a third tab.
--
-- WHY DEFAULT 'active'. Every row that exists predates the concept. Defaulting to
-- 'draft' would have moved the entire installed base into a tab nobody had seen,
-- and defaulting is the one decision here that cannot be undone by reading. Every
-- existing row, and every existing creation path, is unchanged by this migration.
--
-- WHAT DOES NOT CHANGE. Nothing on `portfolio_version`. `is_current`, the partial
-- unique index enforcing one current version, and the additive restore path all
-- behave exactly as before — status is a property of the portfolio, not of a
-- version, so no immutable version acquires a mutable state. No Phase 2-8 input
-- moves, so no `config_hash` and no `data_fingerprint` changes value.
--
-- Row-level security needs no work: the policy on `portfolio` is keyed on the row's
-- tenant, and a new column on an already-policied table inherits that policy.
--
-- Safe to re-run.

BEGIN;

ALTER TABLE portfolio
    ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'active';

-- Dropped before re-adding so the file is idempotent, per the convention the
-- earlier migrations set.
ALTER TABLE portfolio DROP CONSTRAINT IF EXISTS pf_status;
ALTER TABLE portfolio
    ADD CONSTRAINT pf_status CHECK (status IN ('draft', 'active'));

-- The Models list filters on (status, is_archived) and orders by updated_at. The
-- partial index matches the only query that reads it: archived rows are excluded
-- from both tabs, so they are excluded from the index too.
CREATE INDEX IF NOT EXISTS portfolio_status_idx
    ON portfolio (status, updated_at DESC)
    WHERE NOT is_archived;

COMMIT;
