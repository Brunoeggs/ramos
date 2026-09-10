-- 014: close the api_key tenant-isolation hole that 011 left open on purpose.
--
-- WHAT WAS WRONG, measured rather than reasoned about. On the production
-- database, as the runtime role (NOBYPASSRLS, FORCE RLS enabled), an UNSCOPED
-- connection saw 1,977 api_key rows spanning 466 distinct tenants. Reproduced on
-- the development database at 2,040 rows. The policy 011 installed was:
--
--     USING       (ramos_tenant() IS NULL OR tenant_id = ramos_tenant())
--     WITH CHECK  (ramos_tenant() IS NULL OR tenant_id = ramos_tenant())
--
-- so the NULL branch turns an unscoped connection into a full-table read. 011
-- states this limit in its own header and accepted it, on the grounds that the
-- unscoped path is "four functions long and every one of them is about
-- identity". That reasoning holds only while nothing else runs unscoped -- and
-- `db/platform.py`'s admin functions, `api/admin.py` and `api/publicapi.py` all
-- open `unscoped_session()` routinely. The policy was doing nothing on the one
-- connection kind where it had anything to do.
--
-- THIS IS NOT THE BENCHMARK/SCENARIO PATTERN, and the difference is the whole
-- point. 004 gives those tables `(is_system OR tenant_id = ramos_tenant())` --
-- the branch that survives an absent tenant is gated on a *column*, so it
-- exposes 5 benchmark and 8 scenario rows that are deliberately global product
-- data with a NULL tenant_id. api_key has no `is_system` column and every row
-- belongs to exactly one workspace, so its NULL branch was gated on nothing.
-- **This migration does not touch the benchmark or scenario policies.**
--
-- WHY THE NULL BRANCH EXISTED. A key is resolved before its tenant is known: a
-- caller presents `ramos_sk_...`, the application hashes it, and only the row
-- itself says which workspace it belongs to. That lookup has nothing to scope
-- itself to yet. So the bootstrap is real; what was wrong was paying for it with
-- a table-wide exemption on every unscoped connection in the application.
--
-- ============================================================================
-- WHAT REPLACES IT, AND WHY IT IS NOT A PRIVILEGED FUNCTION
-- ============================================================================
--
-- The first version of this migration answered the bootstrap with a
-- SECURITY DEFINER locator owned by a dedicated `NOLOGIN BYPASSRLS` role. It was
-- rejected, and the reason is a fact about the target platform rather than a
-- matter of taste:
--
--   * FORCE ROW LEVEL SECURITY binds the table's OWNER too -- that is what FORCE
--     is for -- so ownership alone buys a SECURITY DEFINER function nothing. Only
--     BYPASSRLS (or a true superuser) escapes a forced policy.
--   * Assigning BYPASSRLS requires SUPERUSER, or a role that already has it.
--   * On AWS RDS there is no native superuser login. The master user is
--     NOSUPERUSER and holds the managed `rds_superuser` role.
--
-- So that design made production depend on a role the platform may refuse to let
-- anyone create. **This migration requires no new role, no BYPASSRLS, no
-- SECURITY DEFINER and no operator step beyond running it.**
--
-- The bootstrap is answered by the database's own row-level security instead: a
-- second, additive, SELECT-only policy that matches exactly one row -- the row
-- whose `key_hash` the caller has just proved possession of by presenting the
-- secret that hashes to it.
--
--     hash -> set ramos.authn_probe -> SELECT tenant_id -> CLEAR the probe
--          -> scope the connection to that tenant
--          -> read the row, check the user, touch last_used_at   (ordinary RLS)
--
-- WHAT THE PROBE CAN AND CANNOT DO, stated precisely, because "a second
-- permissive policy" is the kind of phrase that hides things:
--
--   * It is `FOR SELECT`. PostgreSQL applies permissive policies per command
--     type: an UPDATE's existing row must satisfy an UPDATE-or-ALL `USING`, a
--     DELETE's must satisfy a DELETE-or-ALL `USING`, and an INSERT's new row must
--     satisfy an INSERT-or-ALL `WITH CHECK`. A SELECT-only policy contributes to
--     none of those. So with a probe installed on an unscoped connection, the
--     probed row is readable and is still not writable, not deletable, and no row
--     can be inserted -- because the only policy those commands consult is the
--     strict tenant one, and `tenant_id = NULL` is NULL, which is not true.
--   * It has no `WITH CHECK` clause at all, so it cannot admit a written row
--     even by accident.
--   * It is granted `TO` the application role, never `TO PUBLIC`.
--   * An unset probe is `NULL` and an empty probe is `NULL` after `NULLIF`, and
--     `key_hash = NULL` is NULL, which is not true. Fail-closed in both cases:
--     the absence of a probe exposes nothing, exactly as the absence of a tenant
--     scope exposes nothing.
--   * It repeats the revocation and expiry predicates, so a revoked or expired
--     key is not even resolvable to a workspace.
--   * `key_hash` is UNIQUE, so the probe can match at most one row, and the
--     lookup is the same index probe it has always been.
--
-- The row it exposes is the row whose secret the caller presented. It therefore
-- discloses nothing to that request which the request did not already hold the
-- credential for.
--
-- WHICH ROLE THE PROBE POLICY IS GRANTED TO. Written per docs/deployment.md
-- section 4 a deployment has `ramos_owner` (owns the tables, runs migrations) and
-- `ramos_app` (connects at runtime, NOBYPASSRLS). The probe belongs to the role
-- that authenticates, which is `ramos_app` -- `ramos_owner` runs jobs and
-- migrations and never resolves a credential. On a development workstation one
-- role does both jobs, and there `ramos_app` does not exist; naming it anyway
-- would make this migration fail on every developer's database.
--
-- So the grantee is resolved once, in three branches, and the middle one is the
-- one that matters:
--
--     ramos_app exists            -> ramos_app                    (production)
--     else current_user is
--          ramos_owner            -> RAISE. Fail closed.          (production,
--                                                                  half-built)
--     else                        -> current_user                 (development)
--
-- The deployment role is itself the signal, so nothing here reads an environment
-- variable or a database name to guess where it is running. A production
-- migration run before `ramos_app` exists stops, with the repair in the message,
-- rather than attaching a one-row api_key window to the role that owns every
-- table in the database. It is never PUBLIC, and the final guard refuses that
-- explicitly whichever branch produced the name.

BEGIN;

-- ------------------------------------------------------- the tenant policy
--
-- Strict equality, both directions. An unscoped connection now matches no row:
-- ramos_tenant() is NULL, and `tenant_id = NULL` is NULL, which is not true.
-- SELECT, UPDATE and DELETE therefore affect zero rows, and INSERT of a
-- tenant-owned key is refused by WITH CHECK.
--
-- Left as `FOR ALL` (the default) deliberately. It is the only policy any write
-- to this table consults, which is what makes the probe below safe to add.
DROP POLICY IF EXISTS api_key_tenant_scope ON api_key;

CREATE POLICY api_key_tenant_scope ON api_key
    USING (tenant_id = ramos_tenant())
    WITH CHECK (tenant_id = ramos_tenant());

-- --------------------------------------------------- the authentication probe
--
-- Built with format(%I) rather than written literally because the grantee is
-- resolved above; the predicate itself is a constant string and interpolates
-- nothing a caller can reach.
DROP POLICY IF EXISTS api_key_authn_probe ON api_key;

DO $$
DECLARE
    grantee name;
BEGIN
    SELECT rolname INTO grantee FROM pg_roles WHERE rolname = 'ramos_app';

    IF grantee IS NULL THEN
        -- FAIL CLOSED ON THE DEPLOYMENT ROLE. `ramos_owner` runs migrations and
        -- owns every table; it is never the role that authenticates a caller. So
        -- if it is the one running this and `ramos_app` does not exist, the
        -- canonical deployment has not been built yet -- and quietly attaching
        -- the probe to the owner would give the migration role a standing
        -- one-row window into api_key that nothing in the application would ever
        -- use and nobody would ever look for.
        --
        -- The role itself is the signal. No environment variable, no database
        -- name, no `RAMOS_ENV`: those are configuration a deployment can get
        -- wrong, whereas the role executing this statement is the deployment.
        IF current_user = 'ramos_owner' THEN
            RAISE EXCEPTION
                'role ramos_app does not exist, and migration 014 refuses to '
                'substitute ramos_owner for it. In the canonical deployment '
                '(docs/deployment.md section 4) ramos_app is created BEFORE the '
                'migrations are run: it is the role that connects at runtime and '
                'the only role that should be able to use the API-key '
                'authentication probe. ramos_owner runs migrations and owns the '
                'tables; it never resolves a credential. Create ramos_app, then '
                're-run this migration.'
                USING ERRCODE = 'insufficient_privilege';
        END IF;

        -- Development and test only. One role there both owns the tables and
        -- runs the application, so `current_user` IS the application role. This
        -- branch is unreachable in the canonical deployment, because either
        -- ramos_app exists (first branch) or ramos_owner raised above.
        grantee := current_user;
    END IF;

    IF grantee IS NULL OR lower(grantee) = 'public' THEN
        RAISE EXCEPTION
            'the authentication probe policy would be granted to PUBLIC. It must '
            'name the application role, so that only the role which authenticates '
            'callers can use it.'
            USING ERRCODE = 'insufficient_privilege';
    END IF;

    EXECUTE format(
        'CREATE POLICY api_key_authn_probe ON api_key'
        '    FOR SELECT'
        '    TO %I'
        '    USING ('
        '        key_hash = NULLIF(current_setting(''ramos.authn_probe'', true), '''')'
        '        AND revoked_at IS NULL'
        '        AND (expires_at IS NULL OR expires_at > now())'
        '    )',
        grantee
    );
END
$$;

COMMENT ON POLICY api_key_authn_probe ON api_key IS
    'API-key authentication bootstrap. Exposes, for SELECT only, the single live '
    'key whose hash the application has just placed in ramos.authn_probe -- so a '
    'connection can learn which workspace a presented credential belongs to '
    'before it has a tenant to scope itself to. The probe is set and cleared '
    'around one statement by db.platform.locate_api_key_tenant; an unset or empty '
    'probe matches no row. Grants no write of any kind. See migration 014.';

-- --------------------------------------------------------------------- FORCE
--
-- Re-asserted rather than assumed, because this migration is idempotent and a
-- re-run must not depend on 011 having been applied first. FORCE stays: without
-- it Postgres exempts the table owner, and both policies above would be present,
-- correct, and completely inert.
ALTER TABLE api_key ENABLE ROW LEVEL SECURITY;
ALTER TABLE api_key FORCE ROW LEVEL SECURITY;

COMMIT;
