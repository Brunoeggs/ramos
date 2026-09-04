-- Fix: split rows duplicated on every re-ingest.
--
-- corporate_action's uniqueness included `amount`, which is NULL for splits. Under
-- Postgres' default NULLS DISTINCT semantics, NULL never conflicts with NULL, so each
-- ingest inserted a fresh copy of every split. Observed as corporate_action growing
-- 745 -> 749 (exactly AAPL's four splits) on a re-run, while bars stayed constant.
--
-- Requires PostgreSQL 15+ for NULLS NOT DISTINCT. We target 17.

BEGIN;

-- Collapse existing duplicates, keeping the earliest row of each logical action.
DELETE FROM corporate_action ca
USING corporate_action keep
WHERE ca.security_id = keep.security_id
  AND ca.action_type = keep.action_type
  AND ca.effective_date = keep.effective_date
  AND ca.amount IS NOT DISTINCT FROM keep.amount
  AND ca.split_factor IS NOT DISTINCT FROM keep.split_factor
  AND ca.id > keep.id;

ALTER TABLE corporate_action
    DROP CONSTRAINT IF EXISTS corporate_action_security_id_action_type_effective_date_amo_key;

-- Re-runnable: Phase 7 added a migration runner, and an ADD CONSTRAINT with no
-- preceding drop made this file fail on a second pass with the constraint it had
-- itself created.
ALTER TABLE corporate_action
    DROP CONSTRAINT IF EXISTS corporate_action_unique_action;

ALTER TABLE corporate_action
    ADD CONSTRAINT corporate_action_unique_action
    UNIQUE NULLS NOT DISTINCT (security_id, action_type, effective_date, amount);

COMMIT;
