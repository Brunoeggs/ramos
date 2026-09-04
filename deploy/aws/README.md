# Ramos on AWS — the files, and the order to use them

The architecture, the reasoning and the cost are in
[docs/deployment-aws.md](../../docs/deployment-aws.md). This file is the runbook.

**Status: authored and reviewed, not executed.** Nothing here has been run
against a real AWS account. The shell scripts parse, the CloudFormation
template parses and its 30 resources all carry a type, and every file is pure
ASCII — but that is a long way from "it works". Deploy into a scratch account
first, and read the change set before you execute it.

---

## The files

| File | What it is |
|---|---|
| `infrastructure.yaml` | CloudFormation: VPC, subnets, security groups, KMS key, IAM role, S3 bucket, RDS instance, EC2 instance, alarms. |
| `bootstrap.sh` | First-boot provisioning of the instance. Idempotent; run it over SSM. |
| `ramos-secrets.service` | Oneshot unit that fetches secrets into tmpfs before the app starts. |
| `fetch-secrets.sh` | What that unit runs. SSM Parameter Store → `/run/ramos/env`. |
| `ramos.service` | The application, under systemd. Replaces the NSSM install. |
| `cloudflared.service` | The tunnel, under systemd, as an unprivileged user. |
| `cloudflared-config.yml` | Tunnel ingress. No credentials in it. |
| `production.env.example` | The non-secret half of the configuration. |
| `cloudwatch-agent.json` | Ships syslog; publishes disk and memory. |
| `backup-logical.sh` | The **secondary** backup: `pg_dump` → S3, for portability. |

Two things are deliberately absent: there is no Docker image and no Terraform.
The application is a single Python process that owns one directory on disk;
containerising it would add an image registry and a volume mount to solve a
problem it does not have. CloudFormation over Terraform only because it needs
no state file and no extra tool.

---

## The order

Steps 1–4 build infrastructure. Steps 5–9 need decisions or credentials that
are not in this repository. Step 10 is the first time anything serves.

### 1. Account posture — before any of this

Not optional and not automatable from here. See §4 of the architecture doc.
Root MFA on and root access keys deleted; an admin IAM identity with MFA;
CloudTrail on in all regions; a budget alarm. Pick the region deliberately —
it decides latency, price and which legal regime holds the client data.

### 2. Deploy the infrastructure

**Region: `us-west-2`.** Decision N3. The template contains no literal region —
every ARN is built from `${AWS::Region}` — so the region is a property of this
command, and of every `aws` command after it. Set it once in your shell so a
later command cannot land a resource somewhere else:

```bash
export AWS_REGION=us-west-2
export AWS_DEFAULT_REGION=us-west-2
```

```bash
aws cloudformation deploy \
  --template-file deploy/aws/infrastructure.yaml \
  --stack-name ramos-production \
  --region us-west-2 \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides AlarmEmail=you@yourfirm.com \
  --no-execute-changeset          # READ IT FIRST
```

Then execute the change set from the console once you have read it. Confirm the
subscription email AWS sends, or the alarms are configured and deliver nothing.

Note the outputs — `DatabaseEndpoint`, `DatabaseMasterSecretArn`,
`BackupBucketName`, `InstanceId`.

### 3. Get onto the instance

```bash
aws ssm start-session --target <InstanceId>
```

No SSH key, no open port, no bastion. If this does not work the instance role
or the SSM agent is the problem — do **not** open port 22 to make progress.

### 4. Provision it

```bash
sudo -i
git clone <your remote> /opt/ramos
cd /opt/ramos && bash deploy/aws/bootstrap.sh
```

It stops before anything can serve, on purpose, and prints the four things that
need a human.

### 5. Database roles

Get the master password (it was never in the template):

```bash
aws secretsmanager get-secret-value --secret-id <DatabaseMasterSecretArn> \
  --query SecretString --output text | jq -er .password
```

`-e` on `jq`, not just `-r`: without it a failed or malformed response prints
the literal string `null` and exits zero, and that is what you would paste into
a `CREATE ROLE ... PASSWORD` statement.

Then, connected as `ramos_master`, create the three roles exactly as
`docs/deployment.md` §4 specifies — that SQL is unchanged by the move to RDS,
because roles, `FORCE ROW LEVEL SECURITY` and `BYPASSRLS` are ordinary
PostgreSQL and RDS implements them identically.

**One thing to verify rather than assume**: `CREATE ROLE ... BYPASSRLS`
normally requires superuser, and the RDS master user is `rds_superuser`, not a
true superuser. If RDS refuses to grant `BYPASSRLS`, `backup-logical.sh` cannot
run — and the *primary* backup, the RDS automated snapshot, is unaffected
because it works at the storage layer and never touches RLS. See §7 of the
architecture doc for what to do instead.

**Run the migrations as `ramos_owner`, never as the master user.** The tables
must not end up owned by the master: `ramos_app`'s isolation from DDL is the
whole point of the split.

```bash
sudo -u ramos env \
  DATABASE_URL='postgresql://ramos_owner:...@<endpoint>:5432/ramos?sslmode=verify-full&sslrootcert=/etc/ramos/rds-ca.pem' \
  /opt/ramos/venv/bin/python -m ramos.jobs.migrate
```

### 6. Secrets

Three parameters, all `SecureString`, all under `/ramos/production/`:

```bash
# The session secret. Generate it -- do not invent one.
SECRET=$(/opt/ramos/venv/bin/python -m ramos.jobs.bootstrap --secret)
aws ssm put-parameter --type SecureString --key-id alias/ramos \
  --name /ramos/production/RAMOS_SESSION_SECRET --value "$SECRET"

# The application's own credential -- ramos_app, NOT ramos_owner.
aws ssm put-parameter --type SecureString --key-id alias/ramos \
  --name /ramos/production/DATABASE_URL \
  --value 'postgresql://ramos_app:...@<endpoint>:5432/ramos?sslmode=verify-full&sslrootcert=/etc/ramos/rds-ca.pem'

aws ssm put-parameter --type SecureString --key-id alias/ramos \
  --name /ramos/production/UW_API_KEY --value '...'
```

`sslmode=verify-full` is the half that checks the certificate; `rds.force_ssl`
in the parameter group is the half that refuses a plaintext connection. Both,
because either alone is defeated by the other end.

Rotate the Unusual Whales key here rather than reusing the workstation's — one
credential, one place it lives, and the old one stays valid until you revoke it.

### 7. The hostname

```bash
sudo sed -i 's/RAMOS_PUBLIC_HOSTNAME/ramos.yourfirm.com/' /etc/ramos/production.env
```

`config.validate` refuses to start while the placeholder is there. That is
deliberate: an unreplaced placeholder is a non-empty list that *looks*
configured and then 421s every real request — a total outage that reads like a
tunnel fault.

### 8. Cloudflare Access with Microsoft Entra ID — BEFORE the tunnel carries traffic

Decision N4 is settled: **Microsoft Entra ID**, because every intended user
already has a company Microsoft account. Not Google Workspace, and **not
one-time PIN as the primary method** — if the Entra configuration cannot be
completed, stop and fix it rather than falling back to email OTP, which is a
possession check on a mailbox and carries none of the firm's Conditional Access
policy.

```
User -> Entra ID (authentication + MFA) -> Cloudflare Access -> Tunnel
     -> Ramos login -> Ramos role/permissions -> PostgreSQL RLS
```

**Access decides whether the person may reach Ramos at all. Ramos still decides
what they may do.** Nothing below touches Ramos's own login, sessions, CSRF,
role permissions, tenant isolation or row-level security — the application is
not modified by any of it, and does not learn that Access exists.

Order matters and the obvious order is wrong: creating the tunnel first makes
the application reachable by anyone who resolves the name, behind nothing but
Ramos's own login, which has no MFA. Do this section, then §9.

---

#### 8a. In Entra — register the application

**Portal:** https://entra.microsoft.com → **Identity → Applications → App
registrations → New registration**

| Field | Value |
|---|---|
| Name | `Cloudflare Access — Ramos` |
| Supported account types | **Accounts in this organizational directory only (Single tenant)** |
| Redirect URI | Platform **Web**, value `https://<your-team-name>.cloudflareaccess.com/cdn-cgi/access/callback` |

**"Single tenant" is the control that stops arbitrary Microsoft accounts**, and
it is enforced by Entra rather than by a rule you could forget in Cloudflare.
A multi-tenant registration would let any `outlook.com` or other-tenant account
reach the Access policy and rely on the email rule alone to stop it.

Find `<your-team-name>` in the Cloudflare Zero Trust dashboard under
**Settings → Custom Pages**, or in the URL of the Zero Trust dashboard itself.
Register the redirect URI exactly, including `https://` and the path — Entra
matches it literally and a mismatch fails at sign-in with `AADSTS50011`.

Then, still in that registration:

- **Certificates & secrets → New client secret.** Set an expiry the firm's
  policy allows and **write the expiry in your calendar** — an expired secret
  breaks sign-in for everyone at once, with an error that points at Cloudflare
  rather than at Entra.
- **API permissions → Microsoft Graph → Delegated:** `openid`, `profile`,
  `email`, `offline_access`. Grant admin consent.
- Only if you intend to write Access policies against Entra **groups** rather
  than email domain: add `GroupMember.Read.All` (Delegated) and
  `Directory.Read.All` (Application), and grant admin consent. Skip both
  otherwise — they are a tenant-wide directory read and are not needed for a
  domain rule.

Copy three values from **Overview**: **Directory (tenant) ID**, **Application
(client) ID**, and the **client secret value** you just created (visible once).

#### 8a-bis. Which of those values are secret

Only one, and it never touches this repository or any machine Ramos runs on.

| Value | Secret? | Where it goes |
|---|---|---|
| Directory (tenant) ID | No — identifying, not secret | Cloudflare dashboard |
| Application (client) ID | No — identifying, not secret | Cloudflare dashboard |
| **Client secret value** | **YES** | **Entra → Cloudflare dashboard, and nowhere else** |
| Cloudflare team name | No | already in the redirect URI |
| Email domain | No | the Access policy |

**The client secret goes from the Entra portal straight into the Cloudflare
dashboard.** Do not paste it into a chat, an issue, a commit, `.env`, an SSM
parameter, or any file in this repository. Ramos never sees it, never needs it,
and has nowhere to put it — the entire Access configuration is out-of-band, so
there is no application change and no new secret in the deployment.

If you need to keep a copy, keep it in the firm's password manager. When it
expires, you rotate it in the same two places and nothing else changes.

#### 8b. In Cloudflare Zero Trust — add Entra as the login method

**Dashboard:** https://one.dash.cloudflare.com → **Settings → Authentication →
Login methods → Add new → Azure AD** (Cloudflare still labels it Azure AD; it
is Entra ID).

| Field | Value |
|---|---|
| Name | `Entra ID` |
| Application ID | the Application (client) ID from 8a |
| Client secret | the client secret value from 8a |
| Directory ID | the Directory (tenant) ID from 8a |
| Proof Key for Code Exchange (PKCE) | **On** |
| Support groups | On only if you added the group permissions above |

**Test** with the button Cloudflare provides before going further. A failure
here is an Entra problem — redirect URI, consent, or secret — and it is far
easier to diagnose now than through an application that will not load.

#### 8c. Create the Access application

**Access → Applications → Add an application → Self-hosted**

| Field | Value |
|---|---|
| Application name | `Ramos` |
| Session duration | **12 hours** — see the note below |
| Public hostname | `ramos.yourfirm.com` (no path: this covers the whole site) |
| Identity providers | **Entra ID only.** Explicitly *uncheck* One-time PIN. |
| Instant Auth | On, so the single provider is used without a chooser screen |

Leaving One-time PIN enabled is the silent failure this decision exists to
avoid: Access would offer it as an alternative, and anyone whose email is
allowed by the policy could sign in with a mailbox code, bypassing every
Conditional Access rule the firm applies in Entra.

**On session duration.** Ramos's own session is 12 hours absolute with a
60-minute idle timeout (`RAMOS_SESSION_HOURS`, `RAMOS_SESSION_IDLE_MINUTES`).
Setting Access materially longer means the outer gate keeps waving a person
through after the inner one has expired — harmless, but it makes the Access
session the effective one for reachability. Matching them keeps a single mental
model. Do **not** set it shorter than an hour: it will interrupt a long export.

#### 8d. The policy

Add one policy, **Action: Allow**:

- **Include → Emails ending in →** `@yourfirm.com`

Use the email-domain rule *in addition to* the single-tenant registration, not
instead of it. Two independent controls: Entra refuses accounts outside the
directory, and Access refuses identities outside the domain.

If you added the group permissions in 8a, prefer **Include → Azure groups →**
a dedicated `Ramos-Users` group. That is the better long-term control, because
removing somebody from one group revokes their access to the application
without touching their mailbox or their Ramos account.

**MFA is Entra's job, not Cloudflare's.** Require it through a **Conditional
Access** policy in Entra scoped to this application, per the firm's own
Microsoft authentication policy. Do not use Cloudflare's own "Require MFA" rule
as the primary control — it asserts what the IdP told it, and the firm's policy
lives in Entra where the rest of its conditions (device state, risk, location)
already are.

---

#### 8e. Two routes Access will break, and what to do about them

This is the part that is easy to miss until something stops working. Access in
front of the whole hostname challenges **every** request with an interactive
browser login. Two callers cannot do that.

| Route | Who calls it | Under Access |
|---|---|---|
| `GET /api/health` | an uptime monitor | **blocked** — no browser, no Entra session |
| `/api/v1/*` | Ramos API keys | **blocked** — the key never gets a chance to be presented |

`GET /login`, `POST /login`, `/static/*` and every screen are fine: those are
browser requests, and the browser has been through Entra by the time they
happen.

**For the health probe** — add a second Access application, scoped to the path,
with a **Bypass** policy:

- Add an application → Self-hosted → hostname `ramos.yourfirm.com`, **path**
  `api/health`
- Policy → **Action: Bypass**, Include → **Everyone**

A more specific path wins over the site-wide application. This makes
`/api/health` publicly reachable, which it already is by design — it answers
`{"status":"ok"}` and nothing else, precisely so that a probe holding no
credential can call it. Everything a caller might want to learn from it lives
behind `/api/health/detail`, which stays covered.

**For the public API** — decide whether you use it at all. If not, leave it
covered by Access: that is strictly safer, and it costs nothing today.

If you do, add a third application on path `api/v1` with an **Action: Service
Auth** policy and a service token (**Access → Service Auth → Service Tokens**).
The caller then sends *both* credentials:

```
CF-Access-Client-Id:     <token id>.access
CF-Access-Client-Secret: <token secret>
Authorization:           Bearer <the Ramos API key>
```

Two credentials for two gates, which is the same structure as the browser path
and is the correct outcome rather than a workaround: Cloudflare decides whether
the caller may reach Ramos, Ramos decides what the key may read. Ramos's own
per-key rate limits and audit trail are unaffected.

**MCP needs nothing.** `ramos.mcp.server` is a local stdio process, is not
mounted on the web application, and never traverses the tunnel.

---

#### 8f. Service Auth for the workstation agent

The Bloomberg workstation agent is **non-interactive**. It cannot complete an
Entra browser challenge, and it must not be given a way to: an agent that could
would be an agent holding a human's identity.

So `/api/agent/*` gets its own path-scoped Access application with a **Service
Auth** policy, and the agent presents **two independent credentials**:

```
agent -> HTTPS -> Cloudflare Access (service token) -> Tunnel
      -> /api/agent/* -> Ramos API key (enrichment:sync) -> enrichment pipeline
```

Neither substitutes for the other, and they answer different questions. The
service token asks *may this machine reach Ramos at all*; the API key asks *what
may this caller do inside it*. That is the same two-gate structure a browser user
goes through — Entra, then Ramos login — so the agent needs no exception to the
architecture, only a non-interactive way through the outer gate.

**Create the service token.**

Access → **Service Auth → Service Tokens → Create Service Token**

| Field | Value |
|---|---|
| Name | `ramos-bloomberg-agent` |
| Duration | 1 year (the shortest your rotation practice supports) |

Cloudflare shows the **Client ID** and **Client Secret once**. The secret is a
secret in the sense §8a-bis means: it goes from that screen into Windows
Credential Manager on the workstation and **nowhere else** — not into this chat,
not into a commit, not into `.env`, not into SSM.

**Create the Access application for the agent path.**

Access → **Applications → Add an application → Self-hosted**

| Field | Value |
|---|---|
| Application name | `Ramos agent API` |
| Public hostname | `ramos.yourfirm.com`, **path** `api/agent` |
| Session duration | No duration / non-persistent |

Policy:

- **Action: Service Auth** *(not Allow — Allow would still expect an identity)*
- Include → **Service Token** → `ramos-bloomberg-agent`

A more specific path wins over the site-wide application, so this replaces the
Entra challenge for `/api/agent/*` and leaves every browser route untouched.

**Do NOT use a Bypass policy here.** Bypass makes the path publicly reachable,
which would leave `/api/agent/*` defended by the Ramos API key alone — one
credential instead of two, and the outer gate silently gone. Bypass is correct
for `/api/health`, which answers `{"status":"ok"}` and nothing else; it is wrong
for anything that writes.

**Three applications now exist**, and the order they are matched in is by path
specificity:

| Path | Policy | Who |
|---|---|---|
| `api/health` | Bypass | an uptime monitor |
| `api/agent` | **Service Auth** | the Bloomberg workstation agent |
| *(site-wide)* | Allow, Entra only | every person |

**Verify it before trusting it**, from the workstation:

```powershell
curl.exe -sS -o NUL -w "%{http_code}
" `
  -H "CF-Access-Client-Id: <id>.access" `
  -H "CF-Access-Client-Secret: <secret>" `
  -H "Authorization: Bearer <the ramos enrichment:sync key>" `
  https://ramos.yourfirm.com/api/agent/universe/head
```

`200` is correct. **`302` or an HTML body means the service token was not
accepted** and Cloudflare is trying to show a login page — which the agent
reports as an outer-auth failure rather than parsing as data. `403` with a JSON
`error` field is the opposite case: Cloudflare let it through and *Ramos*
refused the key.

Those two are deliberately distinguishable, because they need different people:
a service token is issued and revoked in the Cloudflare dashboard and Ramos
knows nothing about it, while an API key is managed on the Ramos settings screen
and Cloudflare knows nothing about it.

#### 8g. What Ramos does with the Entra identity

**Nothing, deliberately.** Access adds a `CF_Authorization` cookie and a
`Cf-Access-Jwt-Assertion` header; Ramos ignores both, and there is no code path
that reads them. A user who clears Entra still meets the Ramos sign-in page and
still needs a Ramos account, a Ramos password and a Ramos role.

That is the property you asked for, and it is worth being explicit that it is
*structural* rather than configured: Ramos has no SSO integration to disable,
no header-trust setting, and no auto-provisioning. There is no way to arrive at
a Ramos session without `pipeline.auth.login` verifying an Argon2id hash.

**One optional hardening, not implemented.** The origin could verify the Access
JWT and refuse any request that did not come through Cloudflare. Today that
adds nothing: uvicorn binds `127.0.0.1` and the security group has no inbound
rule, so nothing *can* reach the origin except through the tunnel. It would
also introduce a JWKS fetch, a key-rotation dependency, and a failure mode where
an unreachable JWKS endpoint refuses every request. Worth revisiting only if the
origin ever becomes directly reachable — which is exactly the condition under
which it stops being optional.

### 9. The tunnel

```bash
cloudflared tunnel login
cloudflared tunnel create ramos-production          # note the UUID
sudo install -o root -g cloudflared -m 0640 \
  ~/.cloudflared/<uuid>.json /etc/cloudflared/<uuid>.json
sudo install -m 0640 -o root -g cloudflared \
  /opt/ramos/deploy/aws/cloudflared-config.yml /etc/cloudflared/config.yml
sudo sed -i "s/RAMOS_TUNNEL_UUID/<uuid>/g;s/RAMOS_PUBLIC_HOSTNAME/ramos.yourfirm.com/" \
  /etc/cloudflared/config.yml
cloudflared tunnel route dns ramos-production ramos.yourfirm.com
```

The credentials file is a bearer credential for the tunnel. It is gitignored
and must stay that way.

**In the Cloudflare dashboard, turn off Rocket Loader, Auto Minify (HTML) and
Email Obfuscation for this hostname.** All three rewrite HTML between the
origin and the browser, and this application's CSP admits exactly one inline
script by SHA-256 of its exact bytes. Any of them silently kills the theme
bootstrap — visible only as a flash of the wrong theme and a console message
nobody opens. Brotli is fine; it does not change the bytes the browser parses.

### 10. The first account

```bash
sudo -u ramos env DATABASE_URL='...ramos_owner...' \
  /opt/ramos/venv/bin/python -m ramos.jobs.bootstrap --email you@yourfirm.com
```

There is no default credential anywhere in the source, and a test asserts it.

### 11. Start

```bash
sudo systemctl enable --now ramos-secrets ramos cloudflared
curl -sS localhost:8000/api/health      # {"status":"ok"}
ss -ltnp | grep 8000                    # 127.0.0.1:8000 ONLY
```

If that last command shows `0.0.0.0:8000`, stop and fix it before going on.

Then from a machine outside AWS:

```bash
curl -sSI https://ramos.yourfirm.com/login
curl -sS -H 'Host: not-your-domain.com' https://ramos.yourfirm.com/login   # expect 421
```

### 12. Backups

RDS automated backups are already on from step 2 — that is the primary, and it
is running whether or not you do this. This adds the portable copy:

**The unit runs as `ramosbackup`, not `ramos`.** `RAMOS_BACKUP_URL` names a
`BYPASSRLS` role — a credential that reads every tenant's rows unscoped, which
is strictly more than the application itself can do. If the internet-facing
process could read it off disk, the S3 split (PutObject but never GetObject)
would be worth nothing: a compromise would skip the backups entirely and take a
live copy. `bootstrap.sh` creates the account and the 0700 directory.

```bash
sudo tee /etc/systemd/system/ramos-backup.service >/dev/null <<'EOF'
[Unit]
Description=Ramos logical backup to S3
After=network-online.target
[Service]
Type=oneshot
User=ramosbackup
Group=ramosbackup
Environment=RAMOS_BACKUP_BUCKET=<BackupBucketName>
EnvironmentFile=/etc/ramos/backup.env
# flock: two overlapping runs would dump the same database twice and race on
# the same local directory. systemd will not start a second instance of this
# unit, but a hand-run invocation during a scheduled one is not covered by that.
ExecStart=/usr/bin/flock -n /var/lib/ramos-backups/.lock /opt/ramos/deploy/aws/backup-logical.sh
# The default is 90 seconds. A dump of an 85 MB database is far inside that
# today; it will not be forever, and the failure mode is a SIGTERM part way
# through with nothing to distinguish it from any other error.
TimeoutStartSec=1800
EOF

sudo tee /etc/systemd/system/ramos-backup.timer >/dev/null <<'EOF'
[Unit]
Description=Nightly Ramos logical backup
[Timer]
OnCalendar=*-*-* 02:30:00 UTC
Persistent=true
RandomizedDelaySec=600
[Install]
WantedBy=timers.target
EOF

sudo install -m 0600 -o ramosbackup -g ramosbackup /dev/null /etc/ramos/backup.env
# put RAMOS_BACKUP_URL (the ramos_backup role) in it
sudo systemctl enable --now ramos-backup.timer

# `;` not `&&` -- if the start fails, the log tail is the one thing you need,
# and && would skip it.
sudo systemctl start ramos-backup.service ; sudo journalctl -u ramos-backup -n 40 --no-pager
```

Confirm the boundary holds:

```bash
sudo -u ramos cat /etc/ramos/backup.env      # must be Permission denied
```

`Persistent=true` runs a missed occurrence after a reboot; cron would simply
skip it. Run the service once by hand — a timer nobody has fired is a
hypothesis.

### 13. Prove a restore

Quarterly, and once before you trust any of this. The commands are printed by
`backup-logical.sh` at the end of every run. **Do not say "backups work" until
a restore has produced matching row counts.**

---

## Updating

```bash
sudo systemctl stop ramos
sudo -u root git -C /opt/ramos pull
sudo /opt/ramos/venv/bin/python -m pip install -r /opt/ramos/requirements-production.txt
sudo /opt/ramos/venv/bin/python -m pip install --no-deps -e /opt/ramos/services/analytics
# migrations as ramos_owner, per step 5
sudo systemctl start ramos
```

**Do not run the test suite here.** `tests/dbguard.py` refuses it — the target
is remote and `RAMOS_ENV=production`, either of which is disqualifying — but
the reason it refuses is worth knowing: the suite creates and force-deletes
tenants, portfolios and price history, and unsetting `DATABASE_URL` does not
help because `config.py` reads `.env` on the first `import ramos`. Test on a
workstation against a scratch database.
