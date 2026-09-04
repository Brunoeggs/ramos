-- 011: row-level security on api_key, the one tenant-owned table that had none.
--
-- Migration 004 enabled and FORCEd row-level security on twenty-three tables and
-- left this one out. `api_key` carries a `tenant_id`, holds a workspace's issued
-- credentials, and was protected only by every existing query remembering to
-- write its own tenant predicate. They all do — `list_api_keys` and
-- `revoke_api_key` both take a `tenant_id` argument and use it. So this closes no
-- live hole; it closes the *class* of hole that 004 exists to close, which is the
-- next query somebody writes against this table.
--
-- The asymmetry with every other policy in 004 is deliberate and is the whole
-- design problem here: **a key is resolved before its tenant is known.** A caller
-- presents `ramos_sk_...`; the application hashes it and looks the row up to find
-- out which workspace it belongs to. That lookup necessarily runs on an unscoped
-- connection — there is nothing yet to scope it to. A policy of the plain
-- `tenant_id = ramos_tenant()` form would make `ramos_tenant()` NULL there, match
-- zero rows, and break API-key authentication completely.
--
-- So the policy binds only when a tenant is in scope:
--
--     ramos_tenant() IS NULL OR tenant_id = ramos_tenant()
--
-- Read honestly, that says: on a request-path connection — every browser request,
-- every screen, every handler, because the middleware always installs a scope
-- once a caller is authenticated — a query against this table can see one
-- workspace's keys and no other, whatever its WHERE clause says. On an unscoped
-- connection it sees everything, exactly as it does today.
--
-- That is a real limit and it is stated rather than glossed: this is a backstop
-- for the scoped path, not for the unscoped one. What makes it worth having is
-- that the unscoped path is four functions long and every one of them is about
-- identity, whereas the scoped path is the entire application.

BEGIN;

ALTER TABLE api_key ENABLE ROW LEVEL SECURITY;

-- FORCE, for the reason 004 gives: without it Postgres exempts the table owner,
-- and this application connects as the role that owns its tables — so the policy
-- would be present, correct, and completely inert.
ALTER TABLE api_key FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS api_key_tenant_scope ON api_key;

CREATE POLICY api_key_tenant_scope ON api_key
    USING (ramos_tenant() IS NULL OR tenant_id = ramos_tenant())
    WITH CHECK (ramos_tenant() IS NULL OR tenant_id = ramos_tenant());

COMMIT;
