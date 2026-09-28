-- RC15: the model risk score becomes a thing somebody decided.
--
-- WHAT THIS REPLACES. Until now no risk score was persisted anywhere. The
-- figure the product displayed was produced at request time by
-- `alignment.modelscale.model_for_name`, which matched a portfolio's NAME
-- against the five canonical strings "Model 1".."Model 5" and returned the
-- midpoint of that model's questionnaire band -- 10, 15, 19, 23, 29. It was
-- always declared a stand-in; the comment that shipped with it said in as many
-- words that there was no persisted assignment to read. This migration is the
-- persisted assignment, and RC15 deletes the name matching outright.
--
-- WHY TWO COLUMNS AND NOT ONE. A portfolio manager classifies a model as a
-- BAND -- "this is an 8 to 10 model" -- and a single stored number could not
-- express it without the application choosing a midpoint, which is the exact
-- inference this release exists to stop making. Two integers, and the display
-- layer decides how to render them.
--
-- WHY ON `portfolio` AND NOT ON `portfolio_version`. Three reasons, in the
-- order they matter:
--
--   1. `portfolio_version` rows are built by a hand-written INSERT with an
--      explicit column list and NO forward-copy of any kind -- `save_version`
--      re-inserts positions from the draft rather than cloning the previous
--      row. A version-level range would have to be threaded through every
--      version-creating path (create, save, restore, duplicate), and the first
--      one anybody forgot would silently null a model's classification on its
--      next save. A column on `portfolio` survives every one of them without
--      being mentioned.
--   2. `portfolio_version` has taken no column in nine phases. Its whole
--      contract is that it is never edited after creation -- one writer
--      module, one UPDATE in the entire codebase, and that one only clears
--      `is_current`. A field a PM is expected to revise is the wrong shape for
--      a table whose promise is that nothing in it changes.
--   3. It is what this codebase already does with exactly this kind of field.
--      `name`, `basis`, `construction_mode`, `rebalance_policy` and `status`
--      are all mutable, portfolio-level, and none of them is pinned per
--      historical version. Where a figure must survive a later edit, Phase 7
--      COPIES it into `AnalysisSnapshot` at build time -- see
--      `SnapshotSource`, which already freezes `portfolio_name` and
--      `rebalance_policy` that way. That, not a version column, is this
--      codebase's mechanism for "what did this say in March".
--
--      So: changing a model's range changes it for the model, and every
--      historical version is read with today's range -- the same semantics
--      `rebalance_policy` has had since Phase 0.
--
-- WHY NULLABLE, WITH NO DEFAULT. There is nothing to default TO. `status`
-- could default to 'active' because every existing row genuinely was active;
-- no model has ever carried a PM-assigned range, so any default would be this
-- migration inventing a classification and attributing it to a person. NULL
-- means "no portfolio manager has classified this model yet", which is a true
-- statement about every row and the one the screens are built to render.
--
-- THE BACKFILL, AND ITS EXACT LIMIT. The five strategic models are given the
-- single-point ranges equal to the figures they display TODAY, so that
-- deploying RC15 changes nothing a reader sees for them and a PM can widen
-- each into a real band when they choose. The predicate is the SAME one the
-- deleted code matched on -- the whole normalised name, never a substring, so
-- "2024 Rebuild" and "Model 3 Income Overlay" match nothing, exactly as they
-- matched nothing before.
--
-- This is a one-time preservation of state that already existed. It is NOT
-- name-based behaviour: after this statement runs, no code path in the
-- application reads a portfolio's name to reach a score, a NEW model called
-- "Model 1" receives nothing, and `test_risk_range.py` asserts that over the
-- executable source. The `WHERE risk_score_min IS NULL` guard means a re-run
-- cannot overwrite a range a PM has since set.
--
-- WHAT DOES NOT CHANGE. Nothing on `portfolio_version`, no position, no
-- holding, no weight. No Phase 2-8 input moves, so no `config_hash` and no
-- `data_fingerprint` changes value. Row-level security needs no work: the
-- policy on `portfolio` is keyed on the row's tenant and a new column on an
-- already-policied table inherits it. No index: nothing filters or orders on
-- these columns, and the Models list already has the index it reads.
--
-- Safe to re-run.

BEGIN;

ALTER TABLE portfolio
    ADD COLUMN IF NOT EXISTS risk_score_min integer;
ALTER TABLE portfolio
    ADD COLUMN IF NOT EXISTS risk_score_max integer;

-- Dropped before re-adding so the file is idempotent, per the convention the
-- earlier migrations set.
--
-- BOTH-OR-NEITHER is enforced here rather than left to the application. A row
-- with a minimum and no maximum is not a range, and every reader would have to
-- invent the missing end or refuse -- so it is made unrepresentable instead.
-- The bounds are 0..32: 32 because the questionnaire has eight questions
-- scoring four apiece and that is the top of the axis, and 0 rather than the
-- questionnaire's own floor of 8 because a PM classifying a cash or
-- short-duration sleeve must be able to place it below anything the
-- questionnaire can say about a person.
ALTER TABLE portfolio DROP CONSTRAINT IF EXISTS pf_risk_range;
ALTER TABLE portfolio
    ADD CONSTRAINT pf_risk_range CHECK (
        (risk_score_min IS NULL AND risk_score_max IS NULL)
        OR (
            risk_score_min IS NOT NULL
            AND risk_score_max IS NOT NULL
            AND risk_score_min >= 0
            AND risk_score_max <= 32
            AND risk_score_min <= risk_score_max
        )
    );

-- The one-time backfill described above. `lower(btrim(regexp_replace(...)))`
-- reproduces `normalise_model_name`'s casefold-and-collapse-whitespace for
-- every name a person types, so it matches the rows the deleted resolver
-- matched and no others.
--
-- NOT character-for-character identical, and the limitation is recorded
-- rather than claimed away -- an earlier draft of this comment said
-- "exactly", and review disproved it in both directions on a live Postgres:
--
--   * Postgres's `\s` collapses U+180E (MONGOLIAN VOWEL SEPARATOR); Python's
--     `str.split()` does not, because Unicode 6.3 reclassified it from Zs to
--     Cf. So a portfolio named `Model<U+180E>1` would be classified here and
--     would NOT have been by the resolver this replaces. That is the
--     fabricating direction, and it is the one worth knowing about.
--   * Python's `str.split()` treats U+001C-U+001F as whitespace and this
--     `\s` does not, so such a name is missed. That direction fails towards
--     "unclassified", which is the safe way round.
--
-- Both need an invisible control character inside a stored portfolio name,
-- and both are bounded to this single run by the `model_risk_backfill`
-- marker below -- so the exposure is one statement against names that already
-- exist, not an ongoing rule. An administrator who finds a model wrongly
-- classified or wrongly skipped corrects it in the builder, which is the
-- authoritative surface either way.
--
-- IT LOOPS OVER TENANTS, AND A BARE `UPDATE` HERE WOULD HAVE BEEN A SILENT
-- PARTIAL BACKFILL. `portfolio` carries FORCE row-level security keyed on
-- `ramos_tenant()`, and FORCE binds the table's owner too -- so a statement
-- runs against whatever tenant the session is scoped to and sees nothing
-- outside it. `jobs.migrate` applies every file on ONE connection, and
-- migration 004 line ~222 does `set_config('ramos.tenant_id', <bootstrap>,
-- false)` -- SESSION-level, deliberately, so its own population statements can
-- see their rows. That scope is still in force when this file runs.
--
-- So the obvious single `UPDATE portfolio SET ... WHERE name = ...` does not
-- no-op: it quietly succeeds for the BOOTSTRAP workspace and silently skips
-- every other one. On a single-workspace database -- which is what a developer
-- checks against -- it looks perfectly correct. On a deployment with a second
-- workspace, that workspace's "Model 1".."Model 5" keep a NULL range while the
-- migration reports success, which is precisely the shape of failure this
-- codebase has written down three times already (the backup that counted
-- `TABLE DATA` entries, the `reltuples` witness, `s3api head-object`).
--
-- `set_config(..., true)` is TRANSACTION-local, so the loop cannot leave the
-- session scoped to the last tenant it touched: at this file's COMMIT the
-- setting reverts to whatever 004 established. `tenant` itself carries no
-- policy, so the driving SELECT sees every workspace.
-- WRITE-ONCE, AND `IS NULL` WAS NOT ENOUGH TO MAKE IT SO.
--
-- `jobs.migrate` keeps no ledger, by design -- it re-executes every file in
-- this directory on every deployment, and every other migration here is
-- written to make that harmless. The `IS NULL` guard below looks like it does
-- that, and against the ordinary "nobody has ever classified this" state it
-- does. But RC15 also ships CLEARING a classification as a supported act: a
-- portfolio manager blanks both boxes, `set_risk_range` writes `NULL, NULL`,
-- and the row lands in exactly the state this guard reads as "never
-- backfilled".
--
-- So without this table the sequence is: RC15 ships and "Model 1" becomes
-- 10-10; a PM deliberately un-classifies it; the next release is deployed;
-- `018` runs again, the NAME still matches, and the range is silently
-- restored from the model's name. That is the precise defect this release
-- exists to remove, reintroduced on a schedule, against the one portfolio
-- most likely to be named "Model 1" in a real workspace.
--
-- The boundary is therefore recorded rather than inferred from the data, the
-- same reasoning `enrichment_epoch` is built on: a boundary you can reopen by
-- editing a row is one somebody reopens without meaning to. It is GLOBAL and
-- not per tenant, because the backfill's whole purpose is to preserve what
-- this deployment displayed the day before RC15 -- a workspace created
-- afterwards has nothing to preserve, and a model somebody names "Model 1"
-- next year must receive nothing.
--
-- No tenant column and no policy: the row holds a timestamp and a count, and
-- no workspace's data.
CREATE TABLE IF NOT EXISTS model_risk_backfill (
    once        boolean     PRIMARY KEY DEFAULT true,
    applied_at  timestamptz NOT NULL DEFAULT now(),
    models      integer     NOT NULL,
    CONSTRAINT mrb_singleton CHECK (once)
);

DO $backfill$
DECLARE
    t         record;
    updated   integer;
    total     integer := 0;
BEGIN
    IF EXISTS (SELECT 1 FROM model_risk_backfill) THEN
        RAISE NOTICE
            'migration 018: backfill already applied, leaving every range as it is';
        RETURN;
    END IF;

    FOR t IN SELECT id FROM tenant ORDER BY id LOOP
        PERFORM set_config('ramos.tenant_id', t.id::text, true);
        UPDATE portfolio
           SET risk_score_min = v.score,
               risk_score_max = v.score
          FROM (VALUES
                    ('model 1', 10),
                    ('model 2', 15),
                    ('model 3', 19),
                    ('model 4', 23),
                    ('model 5', 29)
               ) AS v(canonical, score)
         WHERE lower(btrim(regexp_replace(portfolio.name, '\s+', ' ', 'g')))
               = v.canonical
           AND portfolio.risk_score_min IS NULL
           AND portfolio.risk_score_max IS NULL;
        GET DIAGNOSTICS updated = ROW_COUNT;
        total := total + updated;
    END LOOP;
    -- Recorded INSIDE the same transaction as the updates it describes, so a
    -- failure part way through cannot leave the boundary crossed with the
    -- work undone.
    INSERT INTO model_risk_backfill (models) VALUES (total);

    -- Said out loud rather than assumed, because this codebase has been caught
    -- three times by a check that reported success over a failure -- the
    -- backup counting `TABLE DATA` entries, the `reltuples` witness, the
    -- `s3api head-object` permission. A deployment that prints 0 here on its
    -- FIRST run means the five models were not found and somebody has to
    -- classify them by hand.
    RAISE NOTICE 'migration 018: backfilled % model(s) across all workspaces',
                 total;
END
$backfill$;

COMMIT;
