-- Phase 8, part one: identity, sessions, tenancy, roles, audit.
--
-- This migration turns a trusted single-user application into a multi-tenant one.
-- Everything before it assumed exactly one person could reach the process; from
-- here on, a request carries an identity and every owned row carries a tenant.
--
-- Two things in here are worth reading before editing.
--
-- FIRST: row-level security is the enforcement, not a belt on top of one. The
-- application has roughly a hundred and fifty hand-written SQL statements spread
-- across eight `db/*.py` modules, and a great many of them read a row by its bare
-- primary key. Retrofitting `AND tenant_id = %s` onto every one of them is a
-- change no reviewer can verify by reading, and a single miss is a cross-tenant
-- read. So the predicate lives in the database: every owned table gets a policy
-- keyed on `ramos.tenant_id`, and every one of them is FORCEd so the policy binds
-- the table owner too. A query that forgets its tenant filter now returns no rows
-- instead of somebody else's. With no tenant set at all, nothing is visible —
-- it fails closed, which is the only direction worth failing in.
--
-- The application still passes tenant predicates explicitly on its main read
-- paths, and still checks permissions in `ramos.platform.policy` before acting.
-- RLS answers "which rows exist for this caller"; it says nothing about whether
-- this caller may write them. Both layers are needed and neither replaces the
-- other.
--
-- SECOND: the child tables derive their tenant through an ownership path rather
-- than carrying a copy of it. `position` has no `tenant_id` column; its policy
-- walks position -> portfolio_version -> portfolio. Denormalising the column onto
-- children would make the policies simpler and introduce a way for the copy to
-- disagree with the parent. The paths are written out one per table below, which
-- is also the answer to "what protects a child object somebody requests directly".
--
-- Safe to re-run, like every migration here.

BEGIN;

-- ============================================================ the tenant scope

-- Reads the tenant the current connection is acting for. `true` on
-- current_setting is the missing-is-NULL flag: an unset GUC returns NULL rather
-- than raising, and NULLIF turns the empty string into NULL as well, so both
-- "never set" and "explicitly cleared" mean the same thing. Every policy below
-- compares against this, and `tenant_id = NULL` is NULL, which is not true, which
-- is no rows. That is the fail-closed behaviour, and it is a property of
-- three-valued logic rather than of anything this migration remembered to do.
CREATE OR REPLACE FUNCTION ramos_tenant() RETURNS uuid
    LANGUAGE sql STABLE AS
$$ SELECT NULLIF(current_setting('ramos.tenant_id', true), '')::uuid $$;

-- ============================================================ identity

CREATE TABLE IF NOT EXISTS tenant (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    slug        text        NOT NULL UNIQUE,
    name        text        NOT NULL,
    is_active   boolean     NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- An advisor who signs in. Distinct from `client`, which is a label an advisor
-- puts on a portfolio and has never had credentials; the schema comment on that
-- table has said so since Phase 0 and Phase 8 does not change it.
ALTER TABLE app_user
    ADD COLUMN IF NOT EXISTS password_hash    text,
    ADD COLUMN IF NOT EXISTS is_enabled       boolean     NOT NULL DEFAULT true,
    ADD COLUMN IF NOT EXISTS is_bootstrap     boolean     NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS last_login_at    timestamptz,
    ADD COLUMN IF NOT EXISTS password_set_at  timestamptz,
    ADD COLUMN IF NOT EXISTS updated_at       timestamptz NOT NULL DEFAULT now();

-- Email is the login identifier, and it is matched case-insensitively. Without
-- this a user who signs up as Bruno@example.com cannot sign in as
-- bruno@example.com, and worse, a second account can be created at the address
-- that already exists.
CREATE UNIQUE INDEX IF NOT EXISTS app_user_email_lower_idx ON app_user (lower(email));

CREATE TABLE IF NOT EXISTS tenant_membership (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id  uuid NOT NULL REFERENCES tenant(id)   ON DELETE CASCADE,
    user_id    uuid NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    role       text NOT NULL,
    status     text NOT NULL DEFAULT 'active',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT tm_role   CHECK (role   IN ('owner','admin','member','viewer')),
    CONSTRAINT tm_status CHECK (status IN ('active','suspended')),
    -- One membership per person per tenant. Two rows with different roles is a
    -- question with no answer, and whichever the query happened to order first
    -- would become the answer.
    CONSTRAINT tm_unique UNIQUE (tenant_id, user_id)
);

CREATE INDEX IF NOT EXISTS tm_user_idx ON tenant_membership (user_id, tenant_id);

-- ============================================================ sessions

-- Only the hash is stored. A stolen database gives an attacker no usable session
-- cookie, for the same reason it gives them no usable password.
CREATE TABLE IF NOT EXISTS user_session (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    token_hash   text        NOT NULL UNIQUE,
    user_id      uuid        NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    tenant_id    uuid        REFERENCES tenant(id) ON DELETE CASCADE,
    issued_at    timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL,
    revoked_at   timestamptz,
    user_agent   text,
    client_ip    text
);

CREATE INDEX IF NOT EXISTS us_user_idx    ON user_session (user_id);
CREATE INDEX IF NOT EXISTS us_expiry_idx  ON user_session (expires_at) WHERE revoked_at IS NULL;

-- Login attempts, for backoff. Keyed on both the address tried and the source, so
-- one attacker hammering one account cannot lock its owner out from elsewhere.
CREATE TABLE IF NOT EXISTS login_attempt (
    id          bigserial PRIMARY KEY,
    email_lower text        NOT NULL,
    client_ip   text        NOT NULL DEFAULT '',
    succeeded   boolean     NOT NULL,
    attempted_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS la_email_idx ON login_attempt (email_lower, attempted_at DESC);
CREATE INDEX IF NOT EXISTS la_ip_idx    ON login_attempt (client_ip,   attempted_at DESC);

-- ============================================================ API credentials

CREATE TABLE IF NOT EXISTS api_key (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     uuid NOT NULL REFERENCES tenant(id)   ON DELETE CASCADE,
    user_id       uuid NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    name          text NOT NULL,
    -- The prefix is shown in the UI so a key can be told apart from its siblings.
    -- The secret itself was displayed once at creation and is not recoverable.
    key_prefix    text NOT NULL,
    key_hash      text NOT NULL UNIQUE,
    scopes        text[] NOT NULL DEFAULT '{}',
    created_at    timestamptz NOT NULL DEFAULT now(),
    last_used_at  timestamptz,
    revoked_at    timestamptz,
    expires_at    timestamptz
);

CREATE INDEX IF NOT EXISTS ak_tenant_idx ON api_key (tenant_id) WHERE revoked_at IS NULL;

-- ============================================================ security audit

-- Phase 7's `activity_event` records what a user did to a portfolio, for the
-- user. This records who did what to which object, for whoever has to answer that
-- question later. They are deliberately separate tables: merging them would mean
-- either that ordinary product activity inherits an append-only constraint it does
-- not need, or that security records inherit activity's editability, which they
-- must never have.
--
-- **No foreign keys on the subject columns**, deliberately. An audit record
-- describes something that happened; deleting the workspace or the account it
-- happened in must not edit the record, and with `ON DELETE SET NULL` it did —
-- the cascade issues an UPDATE, which the append-only trigger below then refuses,
-- making a tenant undeletable for as long as anything was ever audited in it.
--
-- Two bad outcomes from one clause: either the audit trail is rewritten by an
-- unrelated deletion, or the deletion is impossible. Keeping the raw identifier
-- gives the third answer — the record still says which workspace, and that
-- workspace no longer exists, which is exactly what happened.
CREATE TABLE IF NOT EXISTS audit_event (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    occurred_at   timestamptz NOT NULL DEFAULT now(),
    tenant_id     uuid,
    user_id       uuid,
    actor_kind    text NOT NULL DEFAULT 'user',
    action        text NOT NULL,
    resource_type text,
    resource_id   text,
    result        text NOT NULL,
    client_ip     text,
    user_agent    text,
    request_id    text,
    detail        jsonb NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT ae_result CHECK (result IN ('allowed','denied','failed')),
    CONSTRAINT ae_actor  CHECK (actor_kind IN ('user','api_key','system'))
);

CREATE INDEX IF NOT EXISTS ae_tenant_idx ON audit_event (tenant_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS ae_action_idx ON audit_event (action,    occurred_at DESC);

-- Append-only, enforced where it cannot be argued with. A privilege revoke is the
-- other half of this and belongs in deployment rather than in a migration that
-- must also run on a developer's machine; the trigger holds regardless of which
-- role connects, including the owner.
CREATE OR REPLACE FUNCTION audit_event_is_append_only() RETURNS trigger
    LANGUAGE plpgsql AS
$$
BEGIN
    RAISE EXCEPTION 'audit_event is append-only (attempted %)', TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$$;

-- Drop the references on a database created before the comment above existed.
ALTER TABLE audit_event DROP CONSTRAINT IF EXISTS audit_event_tenant_id_fkey;
ALTER TABLE audit_event DROP CONSTRAINT IF EXISTS audit_event_user_id_fkey;

DROP TRIGGER IF EXISTS audit_event_no_update ON audit_event;
CREATE TRIGGER audit_event_no_update
    BEFORE UPDATE OR DELETE OR TRUNCATE ON audit_event
    FOR EACH STATEMENT EXECUTE FUNCTION audit_event_is_append_only();

-- ============================================================ bootstrap tenant

-- Every row that exists today was created before tenancy existed. It belongs to
-- one deliberate tenant rather than to NULL, because a NULL that the application
-- reads as "everybody's" is the failure this whole migration exists to prevent.
INSERT INTO tenant (slug, name)
VALUES ('bootstrap', 'Bootstrap workspace')
ON CONFLICT (slug) DO NOTHING;

-- From here on the migration itself acts as the bootstrap tenant, so that the
-- population statements below still see their rows when this file is re-run
-- against a database whose policies are already in force.
SELECT set_config('ramos.tenant_id',
                  COALESCE((SELECT id::text FROM tenant WHERE slug = 'bootstrap'), ''),
                  false);

-- ============================================================ tenant columns

ALTER TABLE portfolio          ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE client             ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE household          ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE risk_profile       ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE benchmark          ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE comparison         ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE scenario           ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE alert_rule         ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE report             ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE analysis_run       ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE activity_event     ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE transition_plan    ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE goal_plan          ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE monitor_evaluation ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;
ALTER TABLE alert_event        ADD COLUMN IF NOT EXISTS tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE;

-- `benchmark` and `scenario` ship a system registry that legitimately belongs to
-- nobody: the five benchmark definitions and the historical scenario windows are
-- part of the product. `is_system` is what distinguishes those from a row whose
-- tenant went missing, so that a NULL tenant is never read as "shared with
-- everyone" by accident. `benchmark` did not have the flag; `scenario` already
-- did, from Phase 6.
ALTER TABLE benchmark ADD COLUMN IF NOT EXISTS is_system boolean NOT NULL DEFAULT false;

-- ============================================================ populate

UPDATE app_user SET is_bootstrap = true
 WHERE lower(email) = 'local@ramos.dev' AND NOT is_bootstrap;

-- Everyone who exists today joins the bootstrap tenant as its owner. There is no
-- other tenant for them to belong to, and leaving a user with no membership would
-- lock them out of data they created.
INSERT INTO tenant_membership (tenant_id, user_id, role, status)
SELECT t.id, u.id, 'owner', 'active'
  FROM tenant t CROSS JOIN app_user u
 WHERE t.slug = 'bootstrap'
ON CONFLICT (tenant_id, user_id) DO NOTHING;

UPDATE portfolio          SET tenant_id = ramos_tenant() WHERE tenant_id IS NULL;
UPDATE client             SET tenant_id = ramos_tenant() WHERE tenant_id IS NULL;
UPDATE household          SET tenant_id = ramos_tenant() WHERE tenant_id IS NULL;
UPDATE risk_profile       SET tenant_id = ramos_tenant() WHERE tenant_id IS NULL;
UPDATE comparison         SET tenant_id = ramos_tenant() WHERE tenant_id IS NULL;
UPDATE alert_rule         SET tenant_id = ramos_tenant() WHERE tenant_id IS NULL;
UPDATE report             SET tenant_id = ramos_tenant() WHERE tenant_id IS NULL;
UPDATE analysis_run       SET tenant_id = ramos_tenant() WHERE tenant_id IS NULL;
UPDATE activity_event     SET tenant_id = ramos_tenant() WHERE tenant_id IS NULL;
UPDATE transition_plan    SET tenant_id = ramos_tenant() WHERE tenant_id IS NULL;
UPDATE goal_plan          SET tenant_id = ramos_tenant() WHERE tenant_id IS NULL;
UPDATE monitor_evaluation SET tenant_id = ramos_tenant() WHERE tenant_id IS NULL;
UPDATE alert_event        SET tenant_id = ramos_tenant() WHERE tenant_id IS NULL;

-- The shipped registries become system rows rather than bootstrap-tenant rows, so
-- a second tenant created tomorrow still sees the benchmarks the product ships.
UPDATE benchmark SET is_system = true
 WHERE user_id IS NULL AND tenant_id IS NULL AND NOT is_system;
UPDATE benchmark SET tenant_id = ramos_tenant()
 WHERE tenant_id IS NULL AND NOT is_system;
UPDATE scenario  SET tenant_id = ramos_tenant()
 WHERE tenant_id IS NULL AND NOT is_system;

-- ============================================================ enforce

-- NOT NULL only after population, and only where a system row is not a legitimate
-- possibility. `benchmark` and `scenario` keep a nullable tenant precisely because
-- `is_system` gives NULL a meaning there; the CHECK below is what stops that
-- meaning from being borrowed by an ordinary row that lost its tenant.
DO $$
DECLARE
    t text;
    orphans bigint;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'portfolio','client','household','risk_profile','comparison','alert_rule',
        'report','analysis_run','activity_event','transition_plan','goal_plan',
        'monitor_evaluation','alert_event'
    ] LOOP
        EXECUTE format('SELECT count(*) FROM %I WHERE tenant_id IS NULL', t) INTO orphans;
        IF orphans > 0 THEN
            RAISE EXCEPTION
                'migration 004: % rows in % still have no tenant; refusing to add NOT NULL',
                orphans, t;
        END IF;
        EXECUTE format('ALTER TABLE %I ALTER COLUMN tenant_id SET NOT NULL', t);
    END LOOP;
END $$;

ALTER TABLE benchmark DROP CONSTRAINT IF EXISTS bm_system_tenant;
ALTER TABLE benchmark ADD  CONSTRAINT bm_system_tenant CHECK (
    (is_system AND tenant_id IS NULL) OR (NOT is_system AND tenant_id IS NOT NULL));

ALTER TABLE scenario DROP CONSTRAINT IF EXISTS sc_system_tenant;
ALTER TABLE scenario ADD  CONSTRAINT sc_system_tenant CHECK (
    (is_system AND tenant_id IS NULL) OR (NOT is_system AND tenant_id IS NOT NULL));

-- ============================================================ default scope

-- Every tenant column defaults to the connection's own scope.
--
-- This is what let Phase 8 add a NOT NULL tenant column to thirteen tables
-- without editing the thirty-odd INSERT statements that write to them. A Phase 7
-- statement that says nothing about tenancy — `INSERT INTO activity_event (kind,
-- summary, ...)` — now lands in the tenant the connection is acting for, because
-- that is what the column defaults to.
--
-- It is also a correctness property rather than a convenience. The default is the
-- *same* expression the row-level policy checks, so a row cannot be inserted into
-- a tenant other than the connection's: omit the column and it is right by
-- construction; state it explicitly and wrong and the WITH CHECK refuses the
-- insert. There is no third outcome.
--
-- With no tenant in scope the default is NULL and the NOT NULL constraint refuses
-- the row — which is the fail-closed direction. A background job that forgets to
-- choose a tenant cannot write one instead.
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'portfolio','client','household','risk_profile','comparison','alert_rule',
        'report','analysis_run','activity_event','transition_plan','goal_plan',
        'monitor_evaluation','alert_event','benchmark','scenario'
    ] LOOP
        EXECUTE format(
            'ALTER TABLE %I ALTER COLUMN tenant_id SET DEFAULT ramos_tenant()', t);
    END LOOP;
END $$;

-- ============================================================ indexes

-- Tenant first in every one of these: every query the application issues now
-- filters on tenant, so a composite that leads with it serves both the scoped
-- lookup and the scoped list. Added from the access paths in `db/*.py`, not
-- speculatively.
CREATE INDEX IF NOT EXISTS portfolio_tenant_idx          ON portfolio (tenant_id, id);
CREATE INDEX IF NOT EXISTS portfolio_tenant_live_idx     ON portfolio (tenant_id) WHERE is_archived = false;
CREATE INDEX IF NOT EXISTS report_tenant_idx             ON report (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS analysis_run_tenant_idx       ON analysis_run (tenant_id, id);
CREATE INDEX IF NOT EXISTS activity_tenant_idx           ON activity_event (tenant_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS alert_rule_tenant_idx         ON alert_rule (tenant_id, id);
CREATE INDEX IF NOT EXISTS monitor_eval_tenant_idx       ON monitor_evaluation (tenant_id, evaluated_at DESC);
CREATE INDEX IF NOT EXISTS alert_event_tenant_idx        ON alert_event (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS risk_profile_tenant_idx       ON risk_profile (tenant_id, subject_id);
CREATE INDEX IF NOT EXISTS transition_tenant_idx         ON transition_plan (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS goal_plan_tenant_idx          ON goal_plan (tenant_id, id);
CREATE INDEX IF NOT EXISTS client_tenant_idx             ON client (tenant_id, id);

-- ============================================================ row-level security
--
-- Every policy is FORCEd. Without FORCE, Postgres exempts the table owner, and
-- this application connects as the role that owns its tables — so the policies
-- would be present, correct, and completely inert.

-- Owned directly: the tenant column is on the row.
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'portfolio','client','household','risk_profile','comparison','alert_rule',
        'report','analysis_run','activity_event','transition_plan','goal_plan',
        'monitor_evaluation','alert_event'
    ] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE  ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I USING (tenant_id = ramos_tenant())'
            ' WITH CHECK (tenant_id = ramos_tenant())', t);
    END LOOP;
END $$;

-- Owned directly, but with a shipped system registry that every tenant may read
-- and no tenant may write.
--
-- The write clause is the interesting half. A tenant-scoped connection may only
-- write its own rows: `tenant_id = ramos_tenant()` fails for a system row, whose
-- tenant is NULL, so no request serving a signed-in person can create, alter or
-- delete a shipped benchmark however the application is asked to.
--
-- Maintaining the registry is still necessary — it is seeded and re-synced when
-- new constituents are ingested — so the second clause permits it precisely when
-- there is no tenant in scope at all. That is a deployment operation
-- (`ramos.jobs.seed`, and the migration runner), never a request: the middleware
-- installs a tenant on every authenticated request, so a request can never
-- satisfy `ramos_tenant() IS NULL`. The condition is the distinction between "the
-- product is being installed" and "somebody is using it".
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['benchmark','scenario'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE  ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I'
            ' USING (is_system OR tenant_id = ramos_tenant())'
            ' WITH CHECK (tenant_id = ramos_tenant()'
            '             OR (is_system AND ramos_tenant() IS NULL))', t);
    END LOOP;
END $$;

-- Owned indirectly. One policy per ownership path, written out rather than
-- generated, because the path is the thing worth reading.

ALTER TABLE portfolio_version ENABLE ROW LEVEL SECURITY;
ALTER TABLE portfolio_version FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON portfolio_version;
CREATE POLICY tenant_isolation ON portfolio_version
    USING (EXISTS (SELECT 1 FROM portfolio p
                    WHERE p.id = portfolio_version.portfolio_id
                      AND p.tenant_id = ramos_tenant()))
    WITH CHECK (EXISTS (SELECT 1 FROM portfolio p
                    WHERE p.id = portfolio_version.portfolio_id
                      AND p.tenant_id = ramos_tenant()));

ALTER TABLE position ENABLE ROW LEVEL SECURITY;
ALTER TABLE position FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON position;
CREATE POLICY tenant_isolation ON position
    USING (EXISTS (SELECT 1 FROM portfolio_version v JOIN portfolio p ON p.id = v.portfolio_id
                    WHERE v.id = position.portfolio_version_id
                      AND p.tenant_id = ramos_tenant()))
    WITH CHECK (EXISTS (SELECT 1 FROM portfolio_version v JOIN portfolio p ON p.id = v.portfolio_id
                    WHERE v.id = position.portfolio_version_id
                      AND p.tenant_id = ramos_tenant()));

ALTER TABLE cash_position ENABLE ROW LEVEL SECURITY;
ALTER TABLE cash_position FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON cash_position;
CREATE POLICY tenant_isolation ON cash_position
    USING (EXISTS (SELECT 1 FROM portfolio_version v JOIN portfolio p ON p.id = v.portfolio_id
                    WHERE v.id = cash_position.portfolio_version_id
                      AND p.tenant_id = ramos_tenant()))
    WITH CHECK (EXISTS (SELECT 1 FROM portfolio_version v JOIN portfolio p ON p.id = v.portfolio_id
                    WHERE v.id = cash_position.portfolio_version_id
                      AND p.tenant_id = ramos_tenant()));

ALTER TABLE transaction ENABLE ROW LEVEL SECURITY;
ALTER TABLE transaction FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON transaction;
CREATE POLICY tenant_isolation ON transaction
    USING (EXISTS (SELECT 1 FROM portfolio p
                    WHERE p.id = transaction.portfolio_id AND p.tenant_id = ramos_tenant()))
    WITH CHECK (EXISTS (SELECT 1 FROM portfolio p
                    WHERE p.id = transaction.portfolio_id AND p.tenant_id = ramos_tenant()));

ALTER TABLE tax_lot ENABLE ROW LEVEL SECURITY;
ALTER TABLE tax_lot FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON tax_lot;
CREATE POLICY tenant_isolation ON tax_lot
    USING (EXISTS (SELECT 1 FROM position s
                     JOIN portfolio_version v ON v.id = s.portfolio_version_id
                     JOIN portfolio p         ON p.id = v.portfolio_id
                    WHERE s.id = tax_lot.position_id AND p.tenant_id = ramos_tenant()))
    WITH CHECK (EXISTS (SELECT 1 FROM position s
                     JOIN portfolio_version v ON v.id = s.portfolio_version_id
                     JOIN portfolio p         ON p.id = v.portfolio_id
                    WHERE s.id = tax_lot.position_id AND p.tenant_id = ramos_tenant()));

ALTER TABLE benchmark_component ENABLE ROW LEVEL SECURITY;
ALTER TABLE benchmark_component FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON benchmark_component;
CREATE POLICY tenant_isolation ON benchmark_component
    USING (EXISTS (SELECT 1 FROM benchmark b
                    WHERE b.id = benchmark_component.benchmark_id
                      AND (b.is_system OR b.tenant_id = ramos_tenant())))
    WITH CHECK (EXISTS (SELECT 1 FROM benchmark b
                    WHERE b.id = benchmark_component.benchmark_id
                      AND (b.tenant_id = ramos_tenant()
                           OR (b.is_system AND ramos_tenant() IS NULL))));

ALTER TABLE comparison_subject ENABLE ROW LEVEL SECURITY;
ALTER TABLE comparison_subject FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON comparison_subject;
CREATE POLICY tenant_isolation ON comparison_subject
    USING (EXISTS (SELECT 1 FROM comparison c
                    WHERE c.id = comparison_subject.comparison_id
                      AND c.tenant_id = ramos_tenant()))
    WITH CHECK (EXISTS (SELECT 1 FROM comparison c
                    WHERE c.id = comparison_subject.comparison_id
                      AND c.tenant_id = ramos_tenant()));

COMMIT;
