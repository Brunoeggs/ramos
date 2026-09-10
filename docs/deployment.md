# Deploying Ramos on your own computer, reachable from the Internet

> ## ⚠ This is no longer the production plan
>
> **Production moved to AWS.** The target architecture is
> [deployment-aws.md](deployment-aws.md); the runbook is
> [deploy/aws/README.md](../deploy/aws/README.md).
>
> **Do not run `scripts/deploy-elevated.ps1`.** It moves database ownership with
> `REASSIGN OWNED BY`, which is one-way, creates a Windows service account and
> installs two Windows services — all against an architecture that is being
> replaced. Its *SQL* is still correct and is still the role model AWS uses
> (`ramos_owner` owns, `ramos_app` runs with `NOBYPASSRLS`, `ramos_backup` reads
> with it); its *mechanics* are not.
>
> **What in here still applies**, because the Bloomberg workstation is still a
> Windows PC and still holds the master workbooks:
>
> | Section | Why it still matters |
> |---|---|
> | §10 The Bloomberg master workbook | Unchanged on the workstation. How it reaches AWS is decision N1. |
> | §12 Backups | The master workbooks are irreplaceable and are not in RDS. The `pg_dump` half becomes moot once the database is. |
> | §15 The host itself | Windows Update, Defender, RDP off, standard user. |
> | §15 Norton | Only if the workstation still makes Unusual Whales calls. Not an AWS gate. |
> | BitLocker | Still right for the workstation. Not the AWS control — EBS, RDS and S3 encryption are. |
>
> Everything else — NSSM, `icacls`, Task Scheduler, `postgresql.conf`,
> `pg_hba.conf`, the firewall rules, the router discussion — is superseded.
> §3 of [deployment-aws.md](deployment-aws.md) maps every one of them to its
> replacement. Nothing has been deleted.

This is the whole path from "it runs in VS Code" to "an advisor opens it from a
hotel". Read §1 before doing anything else — the architecture decision is what
makes the rest of it short.

The machine stays yours. Postgres stays on it. The Bloomberg master workbook
stays on it, opened by Excel by you, exactly as it is today. Nothing in here
changes the refresh-and-save workflow.

---

## 1. The architecture, and why it is this one

```
    the advisor's browser
            │  HTTPS, certificate managed by Cloudflare
            ▼
    Cloudflare's edge          ← the only thing exposed to the Internet
            │  an outbound tunnel your machine opened
            ▼
    cloudflared, on your PC
            │  plain HTTP over the loopback interface
            ▼
    uvicorn  127.0.0.1:8000
            │
            ▼
    Postgres 127.0.0.1:5432    ← never leaves the machine
    the Bloomberg master .xlsx ← never served, never uploaded
```

**Use a Cloudflare Tunnel.** Not because it is the only thing that works, but
because of what it removes. The alternative — forwarding a router port to this
machine and terminating TLS locally with Caddy — needs all of the following to
be right and to *stay* right: an inbound firewall rule, a router port-forward, a
dynamic-DNS updater for when your ISP changes your address, an ACME certificate
renewal that must succeed unattended every sixty days, and your home IP address
published in DNS where it can be scanned and attacked directly.

The tunnel needs none of them. `cloudflared` makes an **outbound** connection, so
there is no inbound port, no port-forward, no firewall rule, and no dynamic-DNS
problem — a changed IP address is invisible because nothing is ever connecting
*to* you. Certificates are Cloudflare's and renew without you. Your home address
is never published. And the attack surface reachable from the Internet becomes
one process you did not write and do not have to patch, in front of one loopback
socket.

The cost is real and worth stating: Cloudflare terminates the TLS, so they can
see the traffic. For an internal tool on a home connection that is a better
trade than the six moving parts above, but it is a trade. If your firm's policy
forbids it, §11 has the Caddy alternative and what it costs you.

**Everything below assumes the tunnel.**

### Three scripts do most of this

The prose explains what each step is for; the scripts do it and verify the
result. Read them before running them.

| Script | Elevation | What it does |
|---|---|---|
| `scripts/set-hostname.ps1` | none | Writes the production hostname into `.env` and the tunnel config. |
| `scripts/deploy-elevated.ps1` | **Administrator** | Every step that needs it: the Postgres restart, the three roles, the ownership move, the grants, the service account, the ACLs, the services. It verifies after each one and stops on the first failure. |
| `scripts/backup.ps1` | none | The backup, and `-Verify` for the restore drill. |

`deploy-elevated.ps1` refuses to run unelevated, refuses to proceed past a step
it cannot verify, refuses to start without a recent backup before the one
irreversible step, and exits non-zero if anything was recorded as failed.

---

## 2. Before you start: rotate the credentials

Nothing in the git history leaked — that was checked, and the repository has one
commit, no remote, and `.env` was never tracked. But `.env` on this machine has
been in use through development, so treat this as the moment to start clean.

```powershell
cd C:\Users\Bruno\Desktop\ramos
```

**a. Generate the session secret.** The application refuses to start in
production without it:

```powershell
venv\Scripts\python.exe -m ramos.jobs.bootstrap --secret
```

Copy the value into `.env` as `RAMOS_SESSION_SECRET=`.

**b. Rotate the Unusual Whales key** from their dashboard, and put the new value
in `.env` as `UW_API_KEY=`. The old one has been on a development machine, in a
file, for months.

**c. Give the application its own database role.** See §4.

---

## 3. `.env` for production

Copy `.env.example` and fill it in. The settings that matter for this step:

```ini
RAMOS_ENV=production

RAMOS_SESSION_SECRET=<from step 2a>
UW_API_KEY=<from step 2b>
DATABASE_URL=postgresql://ramos_app:<password>@127.0.0.1:5432/ramos

# The name you will reach it by. Required — without it the process answers to
# any Host header anyone points at it.
RAMOS_ALLOWED_HOSTS=ramos.yourfirm.com

# Behind the tunnel, every request arrives from 127.0.0.1. Without this the
# per-source login throttle would treat the whole Internet as one caller.
# Cloudflare *overwrites* CF-Connecting-IP on every request, so unlike
# X-Forwarded-For it cannot carry a value the caller chose.
RAMOS_CLIENT_IP_HEADER=cf-connecting-ip
RAMOS_TRUST_FORWARDED_FOR=0

# Start conservative. Raise these only after §8 confirms HTTPS is stable.
RAMOS_HSTS_MAX_AGE=86400
RAMOS_HSTS_INCLUDE_SUBDOMAINS=0
RAMOS_HSTS_PRELOAD=0

RAMOS_EXPOSE_DOCS=0
```

### Install from the lock

```powershell
venv\Scripts\python.exe -m pip install -r requirements-production.txt
venv\Scripts\python.exe -m pip install --no-deps -e services/analytics
```

`--no-deps` on the second line is what makes the lock binding rather than
advisory — without it, pip re-resolves against `pyproject.toml`'s open-ended
ranges and installs whatever is newest today. That is not hypothetical: a fresh
resolve on the day this was written would have taken statsmodels 0.15.0 over the
tested 0.14.6, pulling in four packages nothing here has ever run, plus seven
other untested version bumps. `requirements-production.txt` records what was
actually tested; its header explains how to change a pin deliberately.

Then confirm the process agrees the configuration is complete:

```powershell
venv\Scripts\python.exe -c "from ramos.config import settings; settings.security.check_startup(); print('configuration OK')"
```

If anything is missing it prints exactly what and refuses. That refusal is the
feature: every check in it is for a setting whose wrong value leaves a *working*
application that is simply not secure.

---

## 4. The database role

Ramos must not connect as a superuser or as the role that owns its tables.
Owners are exempt from unforced row-level policies, and this application's tenant
isolation *is* row-level policies.

**Two roles, and both have to exist.** `ramos_owner` owns the schema and runs
migrations; `ramos_app` connects at runtime and owns nothing. That split is the
whole point of this section: table
*ownership* carries `ALTER` and `DROP` — including
`ALTER TABLE ... NO FORCE ROW LEVEL SECURITY` — and no role attribute takes that
away. `NOSUPERUSER NOBYPASSRLS` on a role that owns the tables is not
least-privilege; it is a role that can switch the policies off.

(To be exact about what is and is not at risk if you skip this: because
migrations 004 and 011 apply `FORCE`, tenant isolation still holds even for the
owner — only a superuser is exempt. What you lose is the guarantee that the
running application cannot alter its own schema. That is worth having.)

**Read this before running the SQL: on this machine the database already
exists.** Measured, not assumed — `ramos` is there, owned by a role called
`ramos`, holding fifty tables, and neither `ramos_owner` nor `ramos_app` exists
yet. So take the **existing-database path** below, not the fresh-install one.
Running `CREATE DATABASE ramos` here fails with `database "ramos" already
exists`, and the right response to that error is to use the other path, never to
drop anything.

### Existing database — this machine

Run as a Postgres superuser:

```sql
CREATE ROLE ramos_owner LOGIN PASSWORD 'choose-a-long-random-one';
ALTER ROLE ramos_owner NOSUPERUSER NOCREATEROLE NOBYPASSRLS;

CREATE ROLE ramos_app LOGIN PASSWORD 'choose-another-long-random-one';
ALTER ROLE ramos_app NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT;

-- Connect to the right database FIRST. `REASSIGN OWNED BY` only affects the
-- database the connection is currently on, and it does not warn when that is
-- the wrong one -- run it from `postgres` and it reassigns nothing, reports
-- nothing, and leaves you believing the split happened.
\connect ramos

REASSIGN OWNED BY ramos TO ramos_owner;
```

Then apply the grants below — the block under **Fresh install** from
`GRANT CONNECT` onward applies to both paths; only the `CREATE DATABASE` and
`CREATE ROLE` lines above it are fresh-install-only. Verify with the checks
after them. Keep the old `ramos` role until the application has started successfully
as `ramos_app`.

### Fresh install — a machine with no `ramos` database

Run as a Postgres superuser, once:

```sql
-- The role that owns the schema and applies migrations. Used by
-- `ramos.jobs.migrate` and by pg_dump, and by nothing else.
CREATE ROLE ramos_owner LOGIN PASSWORD 'choose-another-long-random-one';
CREATE DATABASE ramos OWNER ramos_owner;
ALTER ROLE ramos_owner NOSUPERUSER NOCREATEROLE NOBYPASSRLS;

-- pgcrypto needs a superuser, once, before the schema is applied.
\connect ramos
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- The role the application connects as. It owns nothing.
CREATE ROLE ramos_app LOGIN PASSWORD 'choose-a-long-random-one';

-- No DDL, no role management, no RLS bypass.
ALTER ROLE ramos_app NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT;

GRANT CONNECT ON DATABASE ramos TO ramos_app;
GRANT USAGE ON SCHEMA public TO ramos_app;

-- TEMPORARY, and it is not optional. Ingesting price bars stages them in a
-- real temporary table (`db/repository.py`, `CREATE TEMPORARY TABLE
-- _bar_stage ... ON COMMIT DROP`), and that runs on the request path -- every
-- ticker onboard and every on-demand refresh, including the one a Download
-- Excel click performs. Postgres grants TEMPORARY to PUBLIC by default, so
-- this works today whether or not you write it; it is written because a
-- hardened install commonly revokes that default, and the failure would be a
-- refresh that breaks with no code having changed. TEMPORARY does not imply
-- CREATE on `public` -- a temp table lives in its own `pg_temp` schema.
GRANT TEMPORARY ON DATABASE ramos TO ramos_app;

-- Note what is NOT granted: no CREATE on the schema, and no ownership of
-- anything. `ramos_app` can read and write rows and can do nothing to the
-- shape of the database.
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO ramos_app;

-- Sequences are needed, despite almost every primary key being a UUID:
-- `login_attempt.id` is `bigserial`, and a row is written on every single
-- sign-in attempt, successful or not.
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO ramos_app;

-- The audit log is append-only. A trigger already refuses UPDATE, DELETE and
-- TRUNCATE on it whichever role connects, and migration 004's own comment says
-- the other half of that guarantee "belongs in deployment rather than in a
-- migration". This is that half. The application only ever INSERTs here, so
-- the privilege it does not need is the privilege it should not hold.
REVOKE UPDATE, DELETE ON audit_event FROM ramos_app;

```

### And these two, as `ramos_owner` — not as the superuser

They are in their own block on purpose. `ALTER DEFAULT PRIVILEGES` attaches to
the role that *creates* the objects, and it is `ramos_owner` that will create
every table a future migration adds. Run as the superuser, they attach to the
superuser's objects instead, silently: no error, and the "future tables are
covered" guarantee above simply does not hold. You would find out when a new
migration's table met its first request with `permission denied`.

```sql
-- connect as ramos_owner, then:
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO ramos_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO ramos_app;
```

### Three roles, and migration 014 does not make it four

Worth saying explicitly, because the alternative was seriously proposed and
rejected. Migration 014 closes a tenant-isolation hole in `api_key`: 011's policy
carried a `ramos_tenant() IS NULL OR ...` branch, so any connection with no
tenant in scope read every workspace's keys — 1,977 rows across 466 tenants,
measured on production.

The bootstrap that branch existed for is real: **a key is resolved before its
tenant is known.** The obvious repair is a `SECURITY DEFINER` locator that can
see past the policy — and it does not work here. `FORCE ROW LEVEL SECURITY`
binds the table's owner too, which is the point of FORCE, so ownership buys such
a function nothing; only `BYPASSRLS` escapes a forced policy, assigning
`BYPASSRLS` requires `SUPERUSER` or a role that already has it, and **AWS RDS
provides no native superuser login** — the master user is `NOSUPERUSER` with the
managed `rds_superuser` role. That design would have made the whole deployment
depend on a role the platform may refuse to create.

So 014 uses row-level security to answer it instead: a second, additive,
**SELECT-only** policy that matches the single live row whose `key_hash` equals
`ramos.authn_probe`, a session setting the application installs for exactly one
statement and clears in a `finally`. No new role, no `BYPASSRLS`, no
`SECURITY DEFINER`, no `GRANT`, and nothing for an operator to do beyond running
`jobs.migrate`. `ramos_app` stays `NOBYPASSRLS`.

**Create `ramos_app` before you migrate.** The probe policy is granted to it, and
014 **refuses to substitute `ramos_owner`** — migrating first fails with
`role ramos_app does not exist, and migration 014 refuses to substitute
ramos_owner for it`. That is deliberate: `ramos_owner` owns every table and never
resolves a credential, so silently attaching the probe to it would leave a
standing one-row `api_key` window that nothing uses and nobody would look for. The
deployment role is itself the signal — nothing here reads an environment variable
or a database name to guess where it is running. On a development workstation,
where one role does both jobs and neither `ramos_app` nor `ramos_owner` exists,
the connecting role is used and that is the only case in which it is.

### The blocking pre-start check

**Run this after migrating and before starting Ramos. If any line disagrees, do
not start.** Nothing in the application verifies this at boot, and every property
below is load bearing — a policy that is present but attached to the wrong role,
or that reads `FOR ALL` instead of `FOR SELECT`, is a hole that looks exactly like
a repair.

```sql
-- as ramos_app, with no tenant and no probe
SELECT count(*) FROM api_key;                     -- MUST be 0, not a number
SELECT rolbypassrls FROM pg_roles WHERE rolname IN ('ramos_app','ramos_owner');
-- MUST be: f, f
SELECT relrowsecurity, relforcerowsecurity FROM pg_class
 WHERE oid = 'api_key'::regclass;                 -- MUST be: t, t
SELECT polname, polcmd, polroles::regrole[],
       pg_get_expr(polqual, polrelid), pg_get_expr(polwithcheck, polrelid)
  FROM pg_policy WHERE polrelid = 'api_key'::regclass ORDER BY polname;
-- MUST be exactly two rows:
--   api_key_authn_probe   r  {ramos_app}  (key_hash = NULLIF(...) AND ...)  NULL
--   api_key_tenant_scope  *  {-}          (tenant_id = ramos_tenant())      (tenant_id = ramos_tenant())
```

A count of `0` is the whole repair, stated as one number. `polcmd` of `r` is
`SELECT`; `*` on the probe row would make the probed key writable and deletable
from an unscoped connection — measured, it does. `{-}` is PUBLIC, correct for the
tenant policy and wrong for the probe; an empty `polroles` on the probe row means
it was granted to every role in the database. A `WITH CHECK` on the probe (a
non-NULL last column) could admit a written row.

`deploy/aws/README.md` §10a is the same check as a script that exits non-zero, and
it is a numbered step in the runbook rather than an appendix.

**Migrations keep the owning role.** `ramos.jobs.migrate` issues DDL, so run it
with `ramos_owner`'s `DATABASE_URL`, not the application's:

```powershell
$env:DATABASE_URL = "postgresql://ramos_owner:<password>@127.0.0.1:5432/ramos"
venv\Scripts\python.exe -m ramos.jobs.migrate
```

`.env` keeps `ramos_app`'s string; the owner's is set only for the length of a
migration. That separation is the point: the running application cannot alter
its own schema.

Verify the split took, from the application's own credential:

```sql
-- as ramos_app
SELECT tableowner FROM pg_tables WHERE tablename = 'portfolio';
-- expect: ramos_owner, never ramos_app
ALTER TABLE portfolio NO FORCE ROW LEVEL SECURITY;
-- expect: ERROR: must be owner of table portfolio
CREATE TEMPORARY TABLE _probe (x int);  DROP TABLE _probe;
-- expect: success -- if this fails, price ingestion and refresh will too
```

**Where this machine stands today**, measured rather than assumed: the
application connects as a role named `ramos`, which is correctly
`NOSUPERUSER` and `NOBYPASSRLS` — and **owns all fifty tables**. Ownership is
the gap: an owner can `ALTER TABLE ... NO FORCE ROW LEVEL SECURITY` and switch
tenant isolation off. Neither `ramos_owner` nor `ramos_app` exists yet. The
migration path is to create both, reassign ownership to `ramos_owner`
(`REASSIGN OWNED BY ramos TO ramos_owner;` run as a superuser), point `.env` at
`ramos_app`, and keep `ramos` only until you have confirmed the application
starts.

Verify the split actually took:

```sql
SELECT rolsuper, rolbypassrls, rolcreaterole
  FROM pg_roles WHERE rolname = 'ramos_app';
-- expect: f | f | f
```

### Postgres must not listen on the network

**On this machine it currently does.** `netstat` shows `0.0.0.0:5432` — every
interface, not just loopback. The Windows firewall has no rule permitting 5432
inbound, so nothing on the LAN can reach it today; that is one misconfigured
firewall rule away from being wrong, and it costs nothing to close properly.

In `postgresql.conf`:

```ini
listen_addresses = 'localhost'
```

In `pg_hba.conf`, keep only local and loopback lines, and use `scram-sha-256`:

```
host    ramos    ramos_app    127.0.0.1/32    scram-sha-256
host    ramos    ramos_app    ::1/128         scram-sha-256
```

Restart Postgres, then confirm:

```powershell
netstat -an | Select-String ":5432"
# expect only 127.0.0.1:5432 and [::1]:5432 — never 0.0.0.0
```

Never forward port 5432 on the router. Nothing outside this machine needs it.

---

## 5. Migrations

With the **owner's** connection string:

```powershell
venv\Scripts\python.exe -m ramos.jobs.migrate
venv\Scripts\python.exe -m ramos.jobs.seed
```

Migration `011_api_key_rls.sql` is part of this pass. Confirm it landed:

```sql
SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'api_key';
-- expect: t | t
```

---

## 6. The first account

There is no default credential anywhere in the source, and a test asserts it.
The first account is created deliberately, from a terminal, with the password
typed at a TTY prompt so it never reaches your shell history:

```powershell
venv\Scripts\python.exe -m ramos.jobs.bootstrap --email you@yourfirm.com
```

There is **no password-reset email**, deliberately — this application has no mail
infrastructure, and a reset flow that half-works is worse than one that is
honestly absent. Recovery is re-running that command, which resets the password
and revokes every existing session for the account. That means account recovery
requires access to this machine. Plan for it before you hand logins to anyone.

---

## 7. Bind uvicorn to loopback, and only loopback

```powershell
venv\Scripts\python.exe -m uvicorn ramos.api.app:app --host 127.0.0.1 --port 8000
```

`--host 127.0.0.1` is the whole control. Not `0.0.0.0`. The tunnel connects to
it over loopback, so nothing else needs to.

**No `--reload` in production.** It runs a second process and restarts on every
file touch, which is right while developing and wrong for a server meant to stay
up.

Confirm the binding:

```powershell
netstat -an | Select-String ":8000"
# expect 127.0.0.1:8000 — if it says 0.0.0.0:8000, stop and fix it
```

### Firewall

Add **no** inbound rule for 8000 or 5432. A loopback-bound socket is not
reachable from the network regardless, and an inbound allow rule is a
contradiction of the whole design. Verify nothing has crept in:

```powershell
Get-NetFirewallRule -Direction Inbound -Enabled True -Action Allow |
  Where-Object { ($_ | Get-NetFirewallPortFilter).LocalPort -match '8000|5432' }
# expect no output
```

---

## 8. The tunnel and the domain

Install `cloudflared`, then:

```powershell
cloudflared tunnel login
cloudflared tunnel create ramos-production
cloudflared tunnel route dns ramos-production ramos.yourfirm.com
```

`C:\Users\Bruno\.cloudflared\config.yml`:

```yaml
tunnel: ramos-production
credentials-file: C:\Users\Bruno\.cloudflared\<tunnel-id>.json

ingress:
  - hostname: ramos.yourfirm.com
    service: http://127.0.0.1:8000
  - service: http_status:404
```

The trailing `http_status:404` is not optional. Without a catch-all the tunnel
will not start, and with a permissive one it becomes a general-purpose proxy into
your machine.

Then, in the Cloudflare dashboard. **Three of these are not optional and are
not obvious**, so they get their own table:

| Setting | Value | Why |
|---|---|---|
| SSL/TLS mode | **Full** | Not Flexible. Flexible lets Cloudflare speak plain HTTP to your side *over the Internet* — not what happens here, but a footgun worth removing. |
| Always Use HTTPS | **on** | This is the plain-HTTP redirect. |
| **Rocket Loader** | **OFF** | Rewrites `<script>` tags and injects its own inline loader. |
| **Auto Minify → HTML** | **OFF** | Strips whitespace inside and around script tags. |
| **Email Obfuscation** | **OFF** | Rewrites any email address in the markup and injects a decoder. |
| Brotli | on is fine | Transport compression only; it does not alter the bytes the browser parses. |

**Why those three matter more than they look.** This application's
Content-Security-Policy allows exactly one inline script, identified by the
SHA-256 hash of its exact bytes — that is the theme bootstrap, and hashing it is
what lets the policy refuse `unsafe-inline` everywhere else. Every one of those
three features rewrites the HTML between the application and the browser. Change
one byte inside or around that script and the hash no longer matches, the
browser silently refuses to run it, and what you see is "the theme flashes on
every page load" or "some button stopped working" — with the actual cause in the
devtools console nobody opens. Rocket Loader is the worst of the three: it
*also* injects an inline script of its own, which the policy has no hash for and
will block outright.

Turn them off before the first real visit, not after the first hour of
debugging.


- **Cloudflare Access** in front of the hostname, if your plan has it. It puts an
  identity check ahead of the application for everyone, which is the cheapest
  bot protection available for an internal tool and is the answer to §18 — a
  challenge at the edge rather than a CAPTCHA on every sign-in.

Run it:

```powershell
cloudflared tunnel run ramos-production
```

### Confirm HTTPS and the headers, from outside

```powershell
curl.exe -sSI https://ramos.yourfirm.com/login
```

Expect `content-security-policy`, `x-content-type-options: nosniff`,
`referrer-policy`, `permissions-policy`, `x-frame-options: DENY`, and
`strict-transport-security: max-age=86400`.

**Only once that is stable** — a week, say, with no certificate or redirect
problems — raise HSTS in `.env`:

```ini
RAMOS_HSTS_MAX_AGE=31536000
RAMOS_HSTS_INCLUDE_SUBDOMAINS=1   # only if EVERY subdomain is and will be HTTPS
RAMOS_HSTS_PRELOAD=1              # only after the above has itself been stable
```

The staging matters. `includeSubDomains` commits every current *and future*
subdomain of `yourfirm.com` to HTTPS; `preload` is baked into browsers and takes
months to undo. Neither is reversible on the timescale of noticing a mistake.

---

## 9. Keeping it running

Two things must survive a reboot: uvicorn and cloudflared. Do not run either
from a VS Code terminal.

Use NSSM, which turns any command into a real Windows service that starts before
login and restarts on crash:

```powershell
nssm install RamosApp "C:\Users\Bruno\Desktop\ramos\venv\Scripts\python.exe" ^
  "-m uvicorn ramos.api.app:app --host 127.0.0.1 --port 8000"
nssm set RamosApp AppDirectory "C:\Users\Bruno\Desktop\ramos"
nssm set RamosApp Start SERVICE_AUTO_START
nssm set RamosApp AppStdout "C:\Users\Bruno\Desktop\ramos\logs\app.log"
nssm set RamosApp AppStderr "C:\Users\Bruno\Desktop\ramos\logs\app.err.log"
nssm set RamosApp AppRotateFiles 1

cloudflared service install
```

Run the service as a **dedicated local account**, not as your own and not as
LocalSystem. That account needs: read on the repository, read/write on
`RAMOS_DATA_DIR`, and read on `.env`. It does not need administrator.

Two consequences of a service account to plan for, because both surprise people:

- **The Bloomberg master workbook must be readable by that account.** You open it
  in Excel as yourself; Ramos reads it as the service. Grant both (§10).
- **Set `Start SERVICE_AUTO_START`**, so the application comes back after a power
  cut without anyone logging in.

Disable sleep and hibernation, or the server is offline whenever the machine
idles:

```powershell
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
```

### Knowing when it is down

Nothing here tells you. Point an external uptime monitor at:

```
https://ramos.yourfirm.com/api/health
```

It answers `{"status":"ok"}` with 200, or `{"status":"degraded"}` with 503 when
the database is unreachable. It deliberately says nothing else — it is public,
because a monitor cannot hold a credential. The detailed view is at
`/api/health/detail`, behind a login.

---

## 10. The Bloomberg master workbook

**Your workflow does not change.** Open the master in Excel on this machine,
Refresh All, wait for Bloomberg, Save. Ramos re-reads the saved file on every
Download Excel click. Advisors never need Bloomberg and never see the file.

What this pass confirmed about it, so you know what is protecting it:

- Its path comes from `RAMOS_DATA_DIR` and the server-resolved tenant — never
  from any request. There is no route, header, form field or parameter that can
  influence it.
- It is not under the `/static` mount and no route serves it. The two routes in
  the application that return a file name their file as a literal constant and
  take no parameter at all, which is a stronger property than sanitizing one.
- The advisor workbook is built in memory and streamed in the response. It is
  never written to disk, so there is no predictable filename and nothing to clean
  up.

The one thing not enforced by the application, because it cannot be: **on the
filesystem, the tenant separation of these files is Windows ACLs.** Postgres
row-level security has no jurisdiction over a folder. Lock it down:

```powershell
icacls "C:\Users\Bruno\Desktop\ramos\data" /inheritance:r
icacls "C:\Users\Bruno\Desktop\ramos\data" /grant "SYSTEM:(OI)(CI)F"
icacls "C:\Users\Bruno\Desktop\ramos\data" /grant "Administrators:(OI)(CI)F"
icacls "C:\Users\Bruno\Desktop\ramos\data" /grant "RamosService:(OI)(CI)M"
icacls "C:\Users\Bruno\Desktop\ramos\data" /grant "Bruno:(OI)(CI)M"

icacls "C:\Users\Bruno\Desktop\ramos\.env" /inheritance:r
icacls "C:\Users\Bruno\Desktop\ramos\.env" /grant "SYSTEM:F" "Administrators:F" "RamosService:R"
```

---

## 11. If you cannot use Cloudflare

Caddy, with a router port-forward. It is a worse trade and here is the bill:

- Ports 80 and 443 forwarded to this machine, so your home IP is in public DNS
  and directly scannable.
- A dynamic-DNS updater, because a residential IP changes.
- ACME renewal every sixty days, unattended, on a machine that must be reachable
  on port 80 for the HTTP challenge — or a DNS challenge with an API token
  stored on the machine.
- You now patch the edge.

`Caddyfile`:

```
ramos.yourfirm.com {
    reverse_proxy 127.0.0.1:8000
    encode gzip
}
```

Caddy obtains and renews the certificate itself and redirects HTTP to HTTPS by
default. Set `RAMOS_TRUST_FORWARDED_FOR=1`, `RAMOS_TRUSTED_PROXY_HOPS=1` and
leave `RAMOS_CLIENT_IP_HEADER` empty — Caddy appends to `X-Forwarded-For` and
the application reads the rightmost trusted hop, which is the entry Caddy wrote.

Uvicorn still binds `127.0.0.1`. That does not change.

---

## 12. Backups

A backup is not valid because a file exists. Restore it before you believe it.

**Before anything else: `pg_dump` cannot dump this database as an ordinary
role, and that is not a bug.** Twenty-seven tables carry `FORCE ROW LEVEL
SECURITY`, and FORCE means the policies bind the table's *owner* too — which is
exactly what makes tenant isolation hold when the application connects as a role
that owns its tables. The consequence is that `pg_dump` run as `ramos_owner`
fails outright:

```
pg_dump: error: query failed: ERROR: query would be affected by
row-level security policy for table "activity_event"
```

This was found by running the backup rather than by reading about it, and it is
the kind of thing that is otherwise discovered on the day it is needed.

**Do not reach for `pg_dump --enable-row-security` to silence it.** That flag
does not grant access — it dumps only the rows the connecting role can currently
*see*, which with no tenant scope set is none of them. It exits zero. You would
get a backup file, of the right shape, containing no client data, and find out
when you restored it.

Create a third role instead. It is read-only and it exists for one job:

```sql
-- BYPASSRLS on a SELECT-only role is the narrow, correct exception: reading
-- every tenant's rows is exactly and only what a backup does. It must never be
-- the role the application connects as.
-- Avoid ? # % @ / in these passwords, or percent-encode them. They go into a
-- connection URL, and a literal '?' in the password makes the URL ambiguous.
CREATE ROLE ramos_backup LOGIN PASSWORD 'a third long random one' BYPASSRLS;
ALTER ROLE ramos_backup NOSUPERUSER NOCREATEDB NOCREATEROLE;
GRANT CONNECT ON DATABASE ramos TO ramos_backup;
GRANT USAGE ON SCHEMA public TO ramos_backup;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO ramos_backup;

-- Sequences too, and this one is easy to leave out. `pg_dump` reads each
-- sequence's current value to dump it, so without SELECT here the dump fails on
-- `login_attempt_id_seq` -- the one `bigserial` in a schema that is otherwise
-- all UUIDs, which is exactly why it gets forgotten.
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO ramos_backup;
```

```sql
-- connect as ramos_owner, then -- so future migrations' tables are covered too:
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO ramos_backup;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON SEQUENCES TO ramos_backup;
```

So the deployment has **three** roles, each unable to do the others' job:

| Role | Owns tables | Writes rows | Bypasses RLS | Used by |
|---|---|---|---|---|
| `ramos_owner` | yes | yes | no | `jobs.migrate`, and nothing else |
| `ramos_app` | no | yes | no | the running application |
| `ramos_backup` | no | no | **yes** | `pg_dump` only |

### Running it

`scripts/backup.ps1` does all of this. It dumps the database, copies the
Bloomberg master and its `.backup` sibling, the export template, and the
migration history, writes a manifest, and prunes anything past the retention
window.

```powershell
$env:RAMOS_BACKUP_URL = "postgresql://ramos_backup:<password>@127.0.0.1:5432/ramos"
.\scripts\backup.ps1 -Destination D:\ramos-backups
```

**`.env` is deliberately not included.** It holds the session secret and the
vendor key, and a backup that carries them makes every copy of the backup a
credential store — on a second disk, with different permissions. Back it up
once, by hand, to wherever you keep passwords.

Put the backups on a **different physical disk** from the database. A single
failing drive that takes both is the commonest way a backup plan turns out to
have been decorative.

### Schedule it

```powershell
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
  -Argument '-NoProfile -ExecutionPolicy Bypass -File "C:\Users\Bruno\Desktop\ramos\scripts\backup.ps1" -Destination "D:\ramos-backups"'
$trigger = New-ScheduledTaskTrigger -Daily -At 2am
Register-ScheduledTask -TaskName "Ramos backup" -Action $action -Trigger $trigger `
  -User "RamosService" -RunLevel Limited
```

**Two things about that command that will otherwise bite, and both fail quietly.**

Without a stored password and an explicit logon type, the task registers as
`Interactive` and runs **only while that account is logged in** — which at 2am it
is not. Register it with credentials:

```powershell
$cred = Get-Credential RamosService
Register-ScheduledTask -TaskName "Ramos backup" -Action $action -Trigger $trigger `
  -User $cred.UserName -Password $cred.GetNetworkCredential().Password `
  -RunLevel Limited
```

And `RAMOS_BACKUP_URL` set with `$env:` in your own shell does not reach a
different account's scheduled task. Set it machine-wide, once, as Administrator:

```powershell
[Environment]::SetEnvironmentVariable(
  'RAMOS_BACKUP_URL',
  'postgresql://ramos_backup:<password>@127.0.0.1:5432/ramos',
  'Machine')
```

Without both, the nightly backup falls back to `.env`'s runtime credential and
hits the RLS refusal every night — loud in its own output, and invisible
anywhere anyone would actually look. Task Scheduler records a non-zero result
and nothing else says a word.

`-Verify` additionally needs `RAMOS_ADMIN_URL` — a role with `CREATEDB`, for the
scratch database. `ramos_backup` deliberately does not have it, because a role
that reads every tenant's rows should not also be able to create databases.

### Prove it restores

```powershell
.\scripts\backup.ps1 -Verify
```

It restores the newest dump into a scratch database, checks that the schema, the
portfolios, the users, the tenants, the price bars and the forced row-level
policies all came back, prints how long it took, and drops the scratch database
whether it passed or failed. Run it now, and once a quarter, and **write down
the date** — an untested backup and no backup differ only in how long it takes
to find out.

## 13. Updating, and rolling back

### The test step does not run against production, ever

The obvious version of this procedure is wrong and would have done real damage,
so it is worth stating before the commands.

`Remove-Item Env:\DATABASE_URL` **does not** disconnect the test suite from
production. It clears the shell override; `ramos/config.py` then loads `.env` on
the first `import ramos` and puts the production `ramos_app` string straight back
into the environment. `tests/conftest.py` has a session-scoped autouse fixture
that scopes the whole run to the **bootstrap tenant** — which is your real
workspace, the one holding MODEL 1 and MODEL 2 — and several modules create
portfolios and call `tests/cleanup.py::purge`, which force-deletes rows.

So a routine update would have run several hundred tests that create and purge
tenants, portfolios and price history **inside the live database**. Verified on
this machine: with the shell variable removed, `settings.database_url` still
resolves to `role=ramos db=ramos`.

**Point the suite at a scratch database.** It is one extra line and it is the
difference between a test run and an incident:

```powershell
# a throwaway database, seeded from the same migrations
$env:DATABASE_URL = "postgresql://ramos_owner:<password>@127.0.0.1:5432/ramos_test"
venv\Scripts\python.exe -m ramos.jobs.migrate
venv\Scripts\python.exe -m pytest services/analytics -q
Remove-Item Env:\DATABASE_URL
```

Create it once, as a superuser: `CREATE DATABASE ramos_test OWNER ramos_owner;`

### The procedure

```powershell
# 1. Back up, and prove the backup is real. Not optional -- step 4 is one-way.
.\scripts\backup.ps1 -Destination C:\Ramos\backups
.\scripts\backup.ps1 -Verify

# 2. Stop the service.
nssm stop RamosApp

# 3. Update the code, and install from the LOCK, not from the ranges.
git pull
venv\Scripts\python.exe -m pip install -r requirements-production.txt
venv\Scripts\python.exe -m pip install --no-deps -e services/analytics

# 4. Migrate, as the OWNER role. .env holds ramos_app's string, which has no
#    DDL rights, so this is set for the length of the migration only.
$env:DATABASE_URL = "postgresql://ramos_owner:<password>@127.0.0.1:5432/ramos"
venv\Scripts\python.exe -m ramos.jobs.migrate
Remove-Item Env:\DATABASE_URL

# 5. Test -- against the SCRATCH database, per the section above.
$env:DATABASE_URL = "postgresql://ramos_owner:<password>@127.0.0.1:5432/ramos_test"
venv\Scripts\python.exe -m ramos.jobs.migrate
venv\Scripts\python.exe -m pytest services/analytics -q
Remove-Item Env:\DATABASE_URL

# 6. Start.
nssm start RamosApp

# 7. Confirm from outside the network.
curl.exe -sS https://RAMOS_PUBLIC_HOSTNAME/api/health
```

### What rollback actually restores, and what it does not

**Code only.** `git checkout <previous>` plus a service restart returns the
application, *if no migration ran*. Migrations are forward-only and there are no
down-scripts, so if step 4 did anything, the only way back is restoring the dump
from step 1.

**And one thing the earlier version of this guide got wrong.** It said to keep
the old `ramos` role "as a fallback". It is not one. `REASSIGN OWNED BY ramos TO
ramos_owner` strips that role's *only* source of privilege on these tables —
ownership; there was never a separate grant to it. From the moment that
statement runs, pointing `.env` back at `ramos` does not restore service, it
fails every query with `permission denied`.

The real rollback from the role split is a restore of a backup taken before it.
`scripts/deploy-elevated.ps1` now refuses to start without one from the last
twenty-four hours, unless you type CONTINUE.

---

## 14. Logs

Uvicorn writes to the files NSSM was pointed at in §9. They contain request
paths, status codes and the request id that appears on every refusal page — and
no secrets: the audit writer scrubs any field whose name contains `password`,
`secret`, `token`, `hash`, `credential` or `authorization` before it is stored.

Security events — sign-ins, failures, lockouts, role changes, key creation and
revocation, cross-tenant denials, every authorization refusal — go to the
append-only `audit_event` table, protected by a database trigger, and are
readable in the application by an administrator.

Restrict the log directory the same way as `.env`:

```powershell
icacls "C:\Users\Bruno\Desktop\ramos\logs" /inheritance:r
icacls "C:\Users\Bruno\Desktop\ramos\logs" /grant "SYSTEM:(OI)(CI)F" "Administrators:(OI)(CI)F" "RamosService:(OI)(CI)M"
```

---

## 15. The host itself

This computer is now a production server. What that means in practice:

- **Windows Update on**, and actually applied. Reboots are cheap here because the
  service auto-starts.
- **Disk encryption on.** Turn on BitLocker. The database, the master workbook
  and `.env` are all on this disk; without it, the security of every client's
  holdings is the physical security of the room.
- **Windows Defender on.** Do not add an exclusion for the repository to make
  something convenient.
- **Remote Desktop off** unless you genuinely need it. If you do, put it behind
  the same tunnel or a VPN, never a forwarded port.
- **A UPS**, if the data matters more than the hardware. A power cut during a
  write is how a database becomes a restore exercise.
- **Sign in as a standard user** for daily work; keep the administrator account
  separate.

### Norton is intercepting TLS, and what was decided

Measured rather than assumed: the certificate presented for
`api.unusualwhales.com` on this machine is issued by **`Norton Web/Mail
Shield`**, not by the vendor's real CA. `SSLKEYLOGFILE` points at a Norton
filter device and Norton's CA is installed in the trust store. So every outbound
HTTPS connection this machine makes — including the ones carrying your Unusual
Whales API key — is terminated by Norton, decrypted, and re-signed.

That is antivirus working exactly as designed. It is also a third party sitting
inside a channel that carries a credential.

**The decision taken: exclude the vendor host, keep Norton on everything else.**
That preserves end-to-end TLS for the traffic that carries a secret, and leaves
Norton inspecting the general web browsing where its value actually is.

To apply it, in the Norton UI:

1. Open Norton → **Settings** → **Firewall** → **Intrusion and Browser
   Protection** (on some builds: **Settings → Antivirus → Scans and Risks**).
2. Find **SSL scanning** / **Encrypted connections scanning** — the exact label
   moves between versions; it is the setting that mentions HTTPS or SSL.
3. Add an exclusion for **`api.unusualwhales.com`**.
4. Confirm it took, from this repository:

   ```powershell
   venv\Scripts\python.exe -c "import ssl,socket,truststore; truststore.inject_into_ssl(); ctx=ssl.create_default_context(); s=socket.create_connection(('api.unusualwhales.com',443),timeout=15); t=ctx.wrap_socket(s,server_hostname='api.unusualwhales.com'); print(dict(x[0] for x in t.getpeercert()['issuer']))"
   ```

   Before the exclusion this prints an issuer of `Norton Web/Mail Shield`. After
   it, expect the vendor's real CA. If it still says Norton, the exclusion did
   not take.

**If your Norton build has no per-host exclusion**, the remaining choices are to
accept the interception (it is a local, trusted product, and the risk is
bounded) or to turn off HTTPS scanning entirely while keeping the rest of
Norton. Both are defensible; neither should be decided by a script.

**Nothing breaks either way.** `RAMOS_USE_OS_TRUSTSTORE=1` already makes the
application verify against the Windows certificate store rather than certifi's
bundle, which is why the vendor calls work at all today. Certificate
verification is never disabled — only redirected.

**None of this affects inbound traffic.** Norton intercepts what this machine
*sends*. Requests arriving through the Cloudflare tunnel do not pass through it.

