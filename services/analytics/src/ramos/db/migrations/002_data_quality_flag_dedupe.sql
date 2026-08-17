-- Fix: identical open data-quality flags accumulated on every re-ingest.
--
-- Three ingests of NVDA produced three copies each of its two bad-bar flags, so the
-- "open flags" count read 6 where there were 2 real problems. A data-quality surface
-- that inflates with re-runs is worse than none.
--
-- An open flag is now unique per (security, issue, day). Re-detection refreshes
-- last_seen_at and detail instead of inserting. Resolved flags are left alone, so
-- history is still preserved -- a problem that recurs after being resolved will
-- correctly appear as a new row.
--
-- NULLS NOT DISTINCT (PG15+) is required: both security_id and day_from are nullable
-- for whole-universe or whole-security flags, and NULL would otherwise never conflict.

BEGIN;

ALTER TABLE data_quality_flag
    ADD COLUMN IF NOT EXISTS last_seen_at timestamptz NOT NULL DEFAULT now();

-- Collapse existing duplicate open flags, keeping the earliest.
DELETE FROM data_quality_flag f
USING data_quality_flag keep
WHERE f.security_id IS NOT DISTINCT FROM keep.security_id
  AND f.issue = keep.issue
  AND f.day_from IS NOT DISTINCT FROM keep.day_from
  AND f.resolved_at IS NULL
  AND keep.resolved_at IS NULL
  AND f.id > keep.id;

CREATE UNIQUE INDEX IF NOT EXISTS data_quality_flag_open_unique
    ON data_quality_flag (security_id, issue, day_from)
    NULLS NOT DISTINCT
    WHERE resolved_at IS NULL;

COMMIT;
