-- ---------------------------------------------------------------------------
-- The migration boundary, as durable evidence.
--
-- Exports read the active enrichment snapshot. A workspace that has never had
-- one -- because it predates snapshots entirely -- may temporarily read the
-- legacy `security_enrichment` store instead, so the AWS migration window is
-- uneventful. That compatibility path ends **permanently** at the first
-- successful activation.
--
-- WHY A TABLE AND NOT A CHECK ON active_snapshot().
--
--   "Has this workspace ever activated a snapshot?" and "does it have one right
--   now?" are different questions, and answering the first with the second is
--   the whole bug this table exists to prevent. An active snapshot can be
--   absent for reasons that have nothing to do with migration state: a bug, a
--   corrupted row, a half-applied migration, a future administrative action
--   that supersedes without replacing. Every one of those would silently
--   reopen the legacy read path on a workspace that had long since crossed the
--   boundary -- and the export would quote the live store while its provenance
--   said nothing was wrong.
--
--   So the crossing is recorded once, on its own row, and never removed.
--
-- WRITE-ONCE BY CONSTRUCTION. The only writer is `db.enrichment.activate_snapshot`,
-- inside the activation transaction, with ON CONFLICT DO NOTHING. There is no
-- UPDATE and no DELETE anywhere in the codebase -- asserted by a test. A failed
-- or rejected activation therefore cannot cross the boundary, because the row
-- is written by the same statement sequence that makes a snapshot active and
-- rolls back with it.
--
-- SCHEDULED FOR REMOVAL. Once every production workspace has crossed, the
-- legacy branch in `pipeline.enrichment.read_for_export` and this table's role
-- in it become dead weight. The table itself is cheap to keep as a record of
-- when each workspace migrated; the *branch* is what should go. See
-- docs/enrichment-handoff.md.
-- ---------------------------------------------------------------------------

BEGIN;

CREATE TABLE IF NOT EXISTS enrichment_epoch (
    tenant_id           uuid        PRIMARY KEY
                                    REFERENCES tenant(id) ON DELETE CASCADE,

    -- When this workspace stopped being allowed to read the legacy store.
    first_activated_at  timestamptz NOT NULL DEFAULT now(),

    -- Which snapshot crossed it. Evidence, not a dependency: the snapshot may
    -- later be superseded or even deleted, and the boundary still holds.
    -- ON DELETE SET NULL rather than CASCADE for exactly that reason -- a
    -- cascade here would delete the boundary along with the snapshot that
    -- created it, which is the failure this table exists to prevent.
    first_snapshot_id   uuid        REFERENCES enrichment_snapshot(id) ON DELETE SET NULL,

    first_generation    bigint      NOT NULL
);

ALTER TABLE enrichment_epoch DROP CONSTRAINT IF EXISTS ee_generation_positive;
ALTER TABLE enrichment_epoch ADD  CONSTRAINT ee_generation_positive CHECK (
    first_generation > 0);

ALTER TABLE enrichment_epoch ENABLE ROW LEVEL SECURITY;
ALTER TABLE enrichment_epoch FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON enrichment_epoch;
CREATE POLICY tenant_isolation ON enrichment_epoch
    USING (tenant_id = ramos_tenant())
    WITH CHECK (tenant_id = ramos_tenant());

COMMIT;
