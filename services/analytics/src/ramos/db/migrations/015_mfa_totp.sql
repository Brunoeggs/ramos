-- 015: mandatory TOTP multi-factor authentication.
--
-- Closes the largest remaining gap recorded in the hardening pass, which said in
-- as many words: "No MFA, which is the largest remaining gap and is recorded as
-- such." A password is the only thing standing between a stolen credential and
-- every tenant's portfolios; this adds a second factor the attacker must also
-- hold, and makes it mandatory rather than optional.
--
-- ============================================================================
-- WHY THESE TABLES ARE NOT UNDER ROW-LEVEL SECURITY
-- ============================================================================
--
-- Every table here is keyed on `user_id` and none carries a `tenant_id` as its
-- owner. That is deliberate and it follows from what a second factor IS: a
-- property of a PERSON, not of a workspace. Somebody who belongs to two
-- workspaces has one authenticator, enrols once, and is challenged once.
--
-- So they join `app_user`, `user_session` and `login_attempt` in the small set
-- of platform tables that sit outside RLS by design -- the set `db/platform.py`
-- documents in its own header, for the chicken-and-egg reason stated there:
-- resolving an identity is HOW a tenant becomes known, so the lookup that finds
-- it cannot be filtered by it. A TOTP challenge is resolved before the session
-- exists, which is before any tenant is chosen.
--
-- THE TENANCY BOUNDARY IS NOT WEAKENED BY THIS, and the reason is that the
-- boundary for MFA was never a row policy. An administrator of workspace A may
-- reset the MFA of somebody in workspace A because `api/admin.py` resolves
-- `store.membership(conn, target, who.tenant_id)` first -- the same predicate
-- that gates every other administrative action on that screen, including
-- removal and password reset. A user id from another workspace has no row there
-- and is refused before anything is written. Adding a `tenant_id` to these
-- tables would not add a check; it would invent a second, conflicting answer to
-- "whose authenticator is this?" for a person who legitimately belongs to two.
--
-- ============================================================================
-- THE SECRET IS ENCRYPTED, NOT HASHED, AND THAT IS NOT A WEAKENING
-- ============================================================================
--
-- A password can be one-way hashed because the server only ever needs to answer
-- "is this the same?". A TOTP secret is different in kind: the server must
-- recompute HMAC(secret, time_step) on every challenge, so it needs the secret
-- itself. It is therefore stored under authenticated encryption -- AES-256-GCM,
-- key from RAMOS_MFA_KEY, never in this database -- and the ciphertext column
-- holds a VERSIONED envelope so a future key rotation can be migrated rather
-- than guessed at. See `ramos/platform/secretbox.py`.
--
-- A database backup therefore contains no usable second factor. The logical
-- backup this deployment already takes (deploy/aws/backup-logical.sh, SSE-KMS
-- to S3) carries ciphertext whose key lives in SSM Parameter Store, which the
-- backup role cannot read.
--
-- ============================================================================
-- WHAT HAPPENS TO EXISTING ACCOUNTS
-- ============================================================================
--
-- Nothing, structurally -- and that is the whole migration strategy. "Not
-- enrolled" is the ABSENCE of a `user_mfa` row, so every account that exists
-- today is already in the correct state the moment this runs. There is no
-- backfill, no UPDATE of `app_user`, no data rewritten, and nothing to get
-- wrong on a production table with live rows.
--
-- The consequence is mandatory enrolment on next sign-in, for everybody,
-- administrators included. There is no grace period and no bypass column,
-- because a bypass that ships to production is a bypass that stays. The
-- administrator's own first login after deployment is an enrolment; the
-- operator runbook says to do that immediately, before telling advisors.
--
-- Rollback is therefore also trivial and non-destructive: the previous
-- application release does not read any of these tables, so leaving them in
-- place costs nothing and destroys nothing. Do NOT drop them to roll back --
-- that would discard live enrolments and force every advisor to enrol again.

BEGIN;

-- ---------------------------------------------------------------- the factor
--
-- ONE ROW PER PERSON, and the primary key is what makes repeated enrolment
-- attempts safe. An advisor who opens the setup page, wanders off, and comes
-- back tomorrow gets a fresh secret written over the old PENDING one by an
-- upsert -- not a second row, not an orphan, and never a second active factor.
-- The status is what separates "a secret has been generated" from "the advisor
-- has proved they hold it", and only the second is an enrolled factor.
CREATE TABLE IF NOT EXISTS user_mfa (
    user_id      uuid PRIMARY KEY REFERENCES app_user(id) ON DELETE CASCADE,
    -- 'pending' -- generated, shown, NOT yet proved. Grants nothing.
    -- 'active'  -- proved by a submitted code. This is an enrolled factor.
    status       text        NOT NULL,
    -- The versioned AES-256-GCM envelope. Never plaintext, never a bare secret.
    secret        text       NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    activated_at timestamptz,
    -- REPLAY GUARD. The time step of the last code this account successfully
    -- used. A code is refused if its step is not strictly greater, so a code
    -- observed over the operator's shoulder (or replayed from a proxy log)
    -- cannot be used a second time inside its own 30-second window.
    --
    -- Stored in the DATABASE rather than in process memory because production
    -- runs two uvicorn workers: a replay cache in Python would be per-worker,
    -- so the same code would be accepted once per worker and the guard would
    -- quietly be worth half of what it looks like.
    last_step    bigint,
    CONSTRAINT user_mfa_status_ck CHECK (status IN ('pending', 'active')),
    -- An active factor has been proved; a pending one has not. Making that an
    -- invariant of the table rather than a convention of the code means a bug
    -- cannot produce an 'active' row that nobody ever verified.
    CONSTRAINT user_mfa_activated_ck CHECK (
        (status = 'active'  AND activated_at IS NOT NULL) OR
        (status = 'pending' AND activated_at IS NULL)
    )
);

COMMENT ON TABLE user_mfa IS
    'One TOTP factor per identity. status=pending means a secret exists and has '
    'NOT been proved -- it authenticates nothing. The secret column is a '
    'versioned AES-256-GCM envelope; the key is RAMOS_MFA_KEY and is never in '
    'this database. See migration 015.';

-- --------------------------------------------------------- the recovery codes
--
-- HASHED, like passwords, because unlike the TOTP secret the server only ever
-- needs to answer "is this the same?" -- there is nothing to recompute. So a
-- database backup contains no usable recovery code either.
--
-- Single-use is enforced by `used_at` plus a conditional UPDATE, not by a
-- DELETE: a consumed code leaves a row behind, which is what lets the audit
-- trail say a recovery code was used without being able to say which one it
-- was to anybody reading the table later.
CREATE TABLE IF NOT EXISTS mfa_recovery_code (
    id         bigserial PRIMARY KEY,
    user_id    uuid        NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    code_hash  text        NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    used_at    timestamptz,
    -- Scoped to the owner, so an identical code generated for two accounts is
    -- two different rows and neither can be used against the other.
    CONSTRAINT mfa_recovery_unique UNIQUE (user_id, code_hash)
);

CREATE INDEX IF NOT EXISTS mrc_user_idx
    ON mfa_recovery_code (user_id) WHERE used_at IS NULL;

COMMENT ON TABLE mfa_recovery_code IS
    'Single-use recovery codes, stored only as salted hashes. Consumed by a '
    'conditional UPDATE of used_at so consumption is atomic. See migration 015.';

-- ------------------------------------------------------------- the challenge
--
-- THE NARROW, SHORT-LIVED STATE BETWEEN PASSWORD AND SESSION, and the reason it
-- is its own table rather than a column on `user_session` is the whole security
-- argument of this feature:
--
--   `pipeline.auth.resolve_session` promotes any live `user_session` row to a
--   full Principal, and the middleware trusts that Principal for every route in
--   the application. A half-authenticated row living in that table would be one
--   forgotten predicate away from being a complete authentication bypass -- and
--   the predicate would have to be remembered in every query that ever reads
--   the table, forever.
--
-- Here, there is nothing to remember. A challenge is not a session, lives in a
-- table no session query names, and `resolve_session` cannot return one because
-- it does not read this table at all. Password-verified-but-MFA-incomplete
-- therefore grants access to exactly nothing, by construction rather than by
-- care.
--
-- Rows are consumed rather than deleted so a replayed challenge token is
-- refused explicitly instead of merely missing.
CREATE TABLE IF NOT EXISTS mfa_challenge (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    -- Hashed like a session token: the plaintext is handed to the browser once
    -- and never stored, so a database read cannot resume somebody's challenge.
    token_hash  text        NOT NULL UNIQUE,
    user_id     uuid        NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    -- The membership the password step selected. Carried so the session that
    -- eventually gets created lands in the same workspace the login chose,
    -- rather than being re-resolved later against a membership list that may
    -- have changed underneath.
    tenant_id   uuid        REFERENCES tenant(id) ON DELETE CASCADE,
    -- 'enroll' -- no active factor yet; this challenge leads to setup.
    -- 'verify' -- an active factor exists; this challenge demands a code.
    purpose     text        NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL,
    consumed_at timestamptz,
    client_ip   text,
    user_agent  text,
    CONSTRAINT mfa_challenge_purpose_ck CHECK (purpose IN ('enroll', 'verify'))
);

CREATE INDEX IF NOT EXISTS mc_user_idx   ON mfa_challenge (user_id);
CREATE INDEX IF NOT EXISTS mc_expiry_idx ON mfa_challenge (expires_at)
    WHERE consumed_at IS NULL;

COMMENT ON TABLE mfa_challenge IS
    'Short-lived password-verified-but-MFA-incomplete state. Deliberately NOT a '
    'user_session row: resolve_session never reads this table, so a challenge '
    'cannot become a Principal. See migration 015.';

-- ------------------------------------------------------------- the throttle
--
-- A SEPARATE CEILING FROM THE PASSWORD, because the two are not comparable. A
-- password has real entropy; a TOTP code is six digits, so an attacker holding
-- a stolen password has a 1-in-a-million guess per try and only needs the
-- throttle to be generous to make that worthwhile. This is counted per ACCOUNT
-- and per SOURCE, mirroring `login_attempt`, and is consulted before any code
-- is checked.
--
-- Keyed on user_id rather than on an email string because by this point the
-- account is already known -- the password step resolved it -- so there is no
-- reason to key on something a caller supplies.
CREATE TABLE IF NOT EXISTS mfa_attempt (
    id           bigserial PRIMARY KEY,
    user_id      uuid        NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    client_ip    text        NOT NULL DEFAULT '',
    succeeded    boolean     NOT NULL,
    attempted_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ma_user_idx ON mfa_attempt (user_id, attempted_at DESC);
CREATE INDEX IF NOT EXISTS ma_ip_idx   ON mfa_attempt (client_ip, attempted_at DESC);

COMMENT ON TABLE mfa_attempt IS
    'Failed-attempt ledger for the MFA challenge, separate from login_attempt '
    'because a six-digit code needs a much tighter ceiling than a password. '
    'See migration 015.';

COMMIT;
