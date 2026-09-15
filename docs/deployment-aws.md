# Ramos in AWS — the production architecture

This supersedes [deployment.md](deployment.md) **as the production plan**. That
document is not wrong and is not retired: it becomes the guide for the
development and Bloomberg workstation, which is still a Windows PC and still
needs most of what it says. What changed is where production lives.

The runbook is [deploy/aws/README.md](../deploy/aws/README.md). This document is
the reasoning: what moved, what it was replaced with, what it costs, and which
decisions are still outstanding.

**Approval status.** The AWS administrator has approved EC2, RDS, S3, Systems
Manager, Secrets Manager, CloudWatch, networking, **Cloudflare Access and
Cloudflare Tunnel**, `us-east-2`, and the existing VPC — which the
administrator refers to as the NY-Platform VPC and which appears in every
command here as `vpc-0d832ea4ad3b12a65` — and has
granted the operator **temporary** administrative access to create the EC2
instance role. **N5 (Multi-AZ) was not part of that and remains open** —
`MultiAZ: false` is a proposal, not a decision. S3 is approved and stays
deferred anyway: the application does not use it, and permission being available
is not a reason to create a bucket.

**Nothing here has been executed.** The templates and scripts are authored,
syntax-checked and reviewed; no AWS account has seen them.

---

## 1. The finding that shapes everything else

The application does not need to change.

Every Windows dependency in this repository is in **operator tooling** —
PowerShell scripts, NSSM, `icacls`, BitLocker, Task Scheduler — and in
**documentation**. Under `services/analytics/src/ramos/` there is:

- no `os.startfile`, no `winreg`, no `ctypes.windll`, no `win32` import
- no `subprocess` call of any kind
- no hardcoded drive letter or backslash path literal
- no `sys.platform` or `platform.system()` branching in application logic
- no `.exe` suffix in any constructed path
- `pathlib` throughout, `os.replace` for atomic publish, `io.BytesIO` +
  `zipfile` for the whole OOXML writer

The only Windows strings are `venv\Scripts\python.exe` in `--help` docstrings.
They will mislead an operator on Linux and they break nothing.

So this is not a port. It is a change of host, a change of database service,
and one genuinely hard problem — the Bloomberg master workbook, §9 — which is
hard because of a *workflow* that cannot run on a headless Linux box, not
because of any code.

Two facts measured on the running system, because they size everything below:

| | |
|---|---|
| Database | **85 MB**, 50 tables, 27 under `FORCE ROW LEVEL SECURITY`, PostgreSQL 17.11 |
| Largest table | `price_bar`, 33 MB, 98,799 rows |
| Extensions | `pgcrypto` and `plpgsql` — both on the RDS allow-list |
| Data directory | **52 KB** — two Bloomberg workbooks and nothing else |
| Application RSS | **108 MB** after importing the full ASGI app |
| Heavy imports at startup | **none** — numpy, pandas, scipy, statsmodels, SQLAlchemy and openpyxl are all declared and none is imported by the running application |

---

## 2. The architecture

```
                    the advisor's browser
                            |  HTTPS, certificate managed by Cloudflare
                            v
                    Cloudflare Access          <- identity, before Ramos sees a request
                            |
                    Cloudflare edge            <- the only thing exposed to the Internet
                            |  an OUTBOUND tunnel the instance opened
                            v
   AWS  +--------------------------------------------------------------+
        |  EXISTING VPC 172.31.0.0/16, us-east-2                        |
        |  (consumed, not created -- see N3 and deploy/aws/README.md 1a)|
        |                                                               |
        |  EXISTING public subnet (route table, not reachability)       |
        |  +---------------------------------------------------+       |
        |  |  EC2  t3.medium x86-64, Ubuntu 24.04, encrypted gp3|       |
        |  |  instance profile: ramos-instance, made by the stack|      |
        |  |                                                    |       |
        |  |   cloudflared  ---- loopback ---->  uvicorn        |       |
        |  |   (systemd)                         127.0.0.1:8000 |       |
        |  |                                     (systemd,      |       |
        |  |                                      2 workers)    |       |
        |  |                                                    |       |
        |  |   security group: NO INBOUND RULES AT ALL          |       |
        |  +---------------------------------------------------+       |
        |            |                        |                         |
        |            | TLS, verify-full       | SSM Session Manager     |
        |            v                        v  (outbound; no SSH)     |
        |  NEW private subnets x2 (no route table entries at all)       |
        |  172.31.252.0/24 + 172.31.253.0/24, two AZs                   |
        |  +---------------------------------------------------+       |
        |  |  RDS PostgreSQL 17.11, PubliclyAccessible=false    |       |
        |  |  encrypted, automated backups, PITR                |       |
        |  |  no RDS Proxy -- see 8, tenant scope is session-   |       |
        |  |  scoped and transaction pooling would leak it      |       |
        |  +---------------------------------------------------+       |
        +--------------------------------------------------------------+

   the Bloomberg workstation (Windows, unchanged)
        Excel + Bloomberg terminal -> master workbook -> §9
```

**Two** independent things have to fail before the application is reachable
directly: uvicorn binds loopback, and the security group has no inbound rule.

Two, not three. An earlier draft of this document counted "no route from the
Internet to the port" as a third control, and that was wrong — in a public
subnet with an Internet Gateway the route to the instance's network interface
already exists, for every port. What stops the packet is the security group, at
the hypervisor, *after* routing. Counting it as a separate layer overstated the
margin the public-subnet decision buys.

The two are mechanistically independent but not *operationally* independent,
which is worth saying plainly: both are edited by the same person through the
same path, and the situation most likely to prompt either — an operator
debugging an unreachable application during an incident — is exactly the one
that prompts **both** ("open the security group *and* rebind to 0.0.0.0"). If
uvicorn were ever exposed directly it would be serving **plaintext HTTP**, since
TLS exists only at Cloudflare's edge, so that particular failure costs session
cookies as well as reachability.

And the design is entirely preventive. There is no detective control in the
template — no AWS Config rule, no EventBridge rule on
`AuthorizeSecurityGroupIngress`, no GuardDuty — so nothing would tell you
prevention had lapsed. An EventBridge rule on ingress changes to
`AppSecurityGroup` is the cheap backstop and is **not** implemented here; a host
firewall (nftables) would be a genuinely independent third preventive layer,
because it is not touched by the same security-group or unit-file edit.

---

## 3. Old control → AWS replacement

| Old control | Why it existed | AWS replacement | Code? | Config? | Operator? |
|---|---|---|---|---|---|
| NSSM service wrapper | uvicorn dies with its terminal; no Windows autostart | `ramos.service` (systemd), `Type=exec`, `Restart=on-failure` | no | new unit | install |
| `RamosService` Windows account + `SeServiceLogonRight` | run as non-admin | `ramos` system user, `nologin`, no home | no | no | `bootstrap.sh` |
| `icacls` on `data\`, `.env`, `logs\` | tenant separation of workbooks is the OS's job | `0700 ramos:ramos` on `/var/lib/ramos` + `ProtectSystem=strict` + `ReadWritePaths=` | no | unit | `bootstrap.sh` |
| BitLocker | disk encryption at rest | **EBS encryption** (KMS CMK) + encrypted RDS + encrypted S3 + encrypted snapshots | no | template | none — on by default |
| Norton TLS interception + `RAMOS_USE_OS_TRUSTSTORE=1` | Norton re-signs vendor certs on that PC | Nothing intercepts TLS on EC2 → `RAMOS_USE_OS_TRUSTSTORE=0` | no | env | none |
| `powercfg` sleep/hibernate off | a sleeping PC serves nothing | EC2 does not sleep | no | no | none |
| Windows Firewall inbound rules | block direct access to 8000/5432 | Security group with **no inbound rules**; RDS SG allows 5432 only from the app SG | no | template | none |
| `postgresql.conf` `listen_addresses`, `pg_hba.conf` | keep Postgres off the network | `PubliclyAccessible=false`, private subnet with no default route, `rds.force_ssl=1` | no | template | none |
| Local desktop PostgreSQL 17.11 | it was already there | **RDS PostgreSQL 17.11** (pinned; verified available in us-east-2), Single-AZ, PITR | no | template | migrate data |
| `scripts/backup.ps1` + Task Scheduler | `pg_dump` to a second local disk | **RDS automated snapshots + PITR** (primary) and `backup-logical.sh` → S3 via a systemd timer (portability) | no | new script | schedule + drill |
| `ramos_backup` with `BYPASSRLS` | `FORCE` RLS blocks `pg_dump` even for the owner | Still needed **only for the logical backup**. RDS snapshots are storage-level and RLS cannot affect them. | no | no | verify RDS grants it |
| `.env` on disk with secrets | nowhere else to put them | **SSM Parameter Store** SecureString → tmpfs `/run/ramos/env` | **no** | new unit | write 3 params |
| `deploy-elevated.ps1` | one elevated pass | `infrastructure.yaml` + `bootstrap.sh` | no | new | run both |
| `set-hostname.ps1` | placeholder substitution in two files | `sed` on `/etc/ramos/production.env` and the tunnel config | no | no | one command |
| Router / dynamic DNS / ACME | home-network exposure | Not applicable — the tunnel is outbound and Cloudflare holds the certificate | no | no | none |
| RDP / console access | administration | **SSM Session Manager** — no key, no open port, logged | no | IAM | none |
| Windows Update / Defender | host hygiene | `unattended-upgrades`, SSM Patch Manager | no | no | schedule |
| PowerShell 5.1 BOM/ASCII rules | PS 5.1 encoding traps | Gone. Bash, UTF-8, no BOM anywhere. | no | no | none |
| `RAMOS_DATA_DIR=./data` relative | resolved against the CWD, two folders on one machine | Absolute `/var/lib/ramos/data` — the fix already in `config._resolve_data_dir` still applies | no | env | none |

**Nothing in the analytics, scenario, risk, alignment, comparison, cockpit or
export engines is touched by any row of this table.** No formula, hash, window,
convention or methodology moves.

---

## 4. EC2 + RDS, or EC2 + local PostgreSQL?

**Recommendation: EC2 + RDS.** Not close, and the deciding factor is not the
one usually cited.

| | A. EC2 + RDS | B. EC2 + local Postgres |
|---|---|---|
| Security | Private subnet, no route to the Internet, TLS forced by parameter group, patching is AWS's | Same instance as the app: one compromise reaches both. You patch it. |
| Backups | Automated snapshots + PITR to any second in 14 days, at the storage layer | You write it, you schedule it, you remember it |
| **Restore of a whole instance** | A console action | Reprovision, reinstall, restore, hope |
| Ops complexity | Version upgrades, parameter changes, monitoring are managed | Yours |
| RLS compatibility | **Identical** — `FORCE ROW LEVEL SECURITY` is ordinary PostgreSQL | Identical |
| Extensions | `pgcrypto` is allow-listed; nothing else is needed | Anything |
| Cost | +~£11/mo for `db.t4g.micro` + £2.30 storage | £0 marginal |
| Failure mode that matters | — | **The app OOMs and takes the database's page cache with it** |

The decisive argument is the last row. This is a single-host deployment with no
worker queue: a batch export of every active model refreshes the union of every
holding, and an analytics engine that allocates badly on one request takes down
whatever shares its memory. On architecture B that is the database. The £11 buys
a bulkhead, and the backup story is a bonus rather than the reason.

**RDS compatibility was checked, not assumed:**

- `pgcrypto` is the only extension. Allow-listed.
- No migration or job requires superuser — no `CREATE ROLE`, no `ALTER SYSTEM`,
  no `CREATE TABLESPACE`, no event triggers, no `pg_catalog` writes. The role
  creation lives in the deployment docs, not in the migrations.
- `COPY _bar_stage ... FROM STDIN` is **client-streamed** through psycopg, not a
  server-side file path. Fully compatible.
- The migration runner is a plain network client. It needs DDL rights and
  nothing else.
- `set_config('ramos.tenant_id', ...)` is a custom GUC placeholder, which any
  PostgreSQL accepts.

**Two RDS-specific constraints, both real:**

1. **Do not put RDS Proxy or pgbouncer in front of this.** `db/engine.py`
   sets the tenant GUC **session-scoped** (`is_local=false`) and relies on it
   across multiple commits — the code's own comment says so, and a previous
   attempt to make it transaction-local was reverted because Postgres discards
   transaction-locals at every commit and the first mid-session commit silently
   unscoped the connection. A transaction-pooling proxy hands the same backend
   to a different logical session between transactions, which is exactly that
   failure with tenant data attached. Session-mode pooling would be safe;
   transaction-mode would not. There is no pool today and none is needed at
   this scale.

2. **`CREATE ROLE ... BYPASSRLS` may be refused.** Normally it requires
   superuser, and the RDS master user is `rds_superuser`. I could not verify
   from here whether RDS permits it. If it does not, `backup-logical.sh` cannot
   run — and the **primary** backup is unaffected, because RDS snapshots operate
   below the SQL layer and RLS has no jurisdiction over them. The fallback for
   portability is `aws rds start-export-task`, which exports a snapshot to S3 as
   Parquet, also below the SQL layer, also RLS-irrelevant. This is decision **N2**.

---

## 5. Network, and whether EC2 needs a public IP

**Yes, and that is the cost-aware secure answer.**

The instance must reach outward: Cloudflare for the tunnel,
`api.unusualwhales.com` for market data, SSM, CloudWatch, S3, apt. There are two
ways to give it that:

| | Private subnet + NAT Gateway | Public subnet + public IPv4 |
|---|---|---|
| Cost | **~£29/mo** + £0.04/GB | **~£3.30/mo** |
| Reachable from the Internet | No | **No** — the security group has no inbound rule |
| Exposed by a security-group mistake | No | Yes |

"Public subnet" describes the route table, not reachability. With zero inbound
rules every unsolicited packet is dropped at the hypervisor; `cloudflared` and
the SSM agent both dial out and neither listens. The honest cost is the last
row — in a private subnet, a security-group edit alone could not expose the
instance. That is precisely why uvicorn also binds `127.0.0.1`: two independent
controls rather than one, so the £26/month saved does not buy a single point of
failure.

- **No inbound SSH, ever.** No key pair is attached to the instance, so SSH
  could not succeed even if a rule appeared.
- **No inbound 8000.** cloudflared reaches uvicorn over loopback.
- **Administration is SSM Session Manager** — no port, no key, no bastion, IAM-
  authorised and logged. `AmazonSSMManagedInstanceCore` is the one AWS-managed
  policy used, because hand-writing its equivalent is how console access breaks
  after an AWS-side API change.
- **IMDSv2 required** (`HttpTokens: required`, hop limit 1). IMDSv1 answers an
  unauthenticated GET, so any server-side request forgery returns the instance
  role's credentials. This is the highest-value single EC2 setting.

---

## 6. Compute sizing

**`t3.medium` — 2 vCPU x86-64, 4 GB, ~£24/mo.** Revised from `t4g.medium`.

- **x86-64**, because it is the architecture this application has actually run
  on. Every wheel in `requirements-production.txt` does publish an aarch64
  manylinux build and ARM is ~20% cheaper, so `t4g.medium` remains the saving
  to take — after the fact rather than before it. `bootstrap.sh` imports all
  eight extension-bearing packages and fails loudly if any does not; verify by
  running it on an ARM instance, not by trusting this paragraph.
- **The architecture is now derived from `InstanceType` alone.** There was a
  separate `UseArm` parameter whose description said the two "must agree", with
  nothing enforcing it — change one and CloudFormation hands an arm64 AMI to an
  x86 instance type, which `RunInstances` refuses at the *end* of a stack that
  already contains a database. The parameter is gone; the pair cannot disagree
  because there is no pair. Moving to ARM is one `--parameter-overrides` value.
- **4 GB, not 2.** Measured 108 MB resident per worker at import, several
  hundred more under a cockpit build, times two workers, plus the page cache.
  `MemoryMax=1500M` on the unit turns a runaway into a killed worker systemd
  restarts, rather than an OOM that takes the SSM agent down with it.
- **Two uvicorn workers**, which is a change from the single Windows process
  and is safe on evidence rather than hope. Every piece of shared state is in
  Postgres or a per-request `ContextVar`: the login throttle counts
  `login_attempt` rows, the API rate limit counts `audit_event` rows, the
  vendor refresh and the enrichment sync each take a
  `pg_try_advisory_xact_lock`, sessions are `user_session` rows, and the CSRF
  token is an HMAC over the shared `RAMOS_SESSION_SECRET`. There is **no
  module-level mutable state and no `lru_cache` anywhere** in the package —
  checked with a grep, not assumed. Drop `--workers 2` to return to the proven
  single-process behaviour.
- **Ubuntu 24.04 LTS**, because it ships Python 3.12 and Amazon Linux 2023
  ships 3.9 — below this project's `requires-python = ">=3.11"`. The
  interpreter version is load-bearing here: this codebase has already shipped a
  construct that was a `SyntaxError` on 3.11 and legal on 3.14, invisible
  because the development interpreter was the newer one. **Run the full suite on
  the target interpreter before cutover.**

Burstable is right for this workload: a cockpit render is ~1.35 s of one core
against a handful of concurrent advisors. If CPU credits ever run out the answer
is `m7g.large`, not a bigger burstable.

---

## 7. Storage

| Path | What | Persist across restart? | Across host replacement? | Size |
|---|---|---|---|---|
| `/var/lib/ramos/data` | **The Bloomberg master workbooks** | yes | **yes — irreplaceable operator work** | 52 KB |
| `/opt/ramos` | Code and the venv | yes | no — redeployable from git | ~400 MB |
| `/etc/ramos` | Non-secret config | yes | recreatable | tiny |
| `/etc/cloudflared/tunnel-token` | **The tunnel connector's bearer token** | yes | **not recreatable from this repository** — re-copied from the Cloudflare dashboard, or the tunnel is rebuilt | tiny |
| `/run/ramos/env` | **Secrets, tmpfs** | **no, by design** | no | tiny |
| RDS volume | The database | yes | yes | 85 MB in 20 GB |

- 30 GB encrypted gp3 root volume. Nothing needs a second volume at these
  sizes; a separate volume for `/var/lib/ramos` would be 52 KB of data on a
  1 GB minimum.
- **No database storage on instance store** — RDS makes that impossible, which
  is another quiet argument for it.
- Secrets are on tmpfs, so they are not in any EBS snapshot.
- A customer-managed KMS key rather than the `aws/ebs` default, for one reason:
  an AWS-managed key's policy cannot be edited, so it cannot be used to *deny*.
  Revoking a compromised role's decrypt permission becomes a policy edit rather
  than a data migration. £0.80/mo.

---

## 8. Secrets

**SSM Parameter Store SecureString**, not Secrets Manager.

Standard-tier parameters are free; Secrets Manager is £0.32 per secret per
month. Secrets Manager's real advantage is managed rotation — and this
application reads its secrets exactly once, at process start. It cannot consume
a rotated credential without a restart, so it would be paying for a feature it
cannot use. Both encrypt with KMS and both are IAM-scoped. Revisit if automated
RDS credential rotation is ever wanted.

The one place Secrets Manager *is* used is the RDS master password, via
`ManageMasterUserPassword: true` — because RDS integrates with it directly, and
the effect is that the master password is never in the template, never in an
output, and never in the CloudFormation event log.

**No application change was needed.** `config._load_dotenv` fills only variables
that are *not already set*, so the real environment always wins. A production
instance ships no `.env` at all; `/etc/ramos/production.env` (non-secret) and
`/run/ramos/env` (secret, tmpfs) are the whole configuration.

The one non-obvious mechanic: fetching happens in a **separate oneshot unit**
ordered before `ramos.service`, not in an `ExecStartPre=`. systemd computes a
service's environment block once, when the service starts, and reads
`EnvironmentFile=` at that moment — before any `ExecStartPre` runs. A pre-start
command that writes the env file writes it too late to be read, and the
application then refuses to boot for want of a secret that does exist by the
time anyone looks.

IAM is scoped to `/ramos/production/*`, not `ssm:*` on `*`, and `kms:Decrypt` is
conditioned on `kms:ViaService = ssm`.

---

## 9. The Bloomberg master workbook

This is the only genuinely hard part, and the investigation changed what the
answer has to be.

### What the workflow actually is

Not "Ramos reads a file the operator saves". It is a **round trip**, and the
server writes first:

1. **Ramos writes the workbook.** `enrichment/workbook.py::save()` builds the
   Universe sheet — one row per security in every active model, with live BQL
   formula columns — and publishes it with a same-directory temp file, an
   openpyxl re-open to validate, a `.backup.xlsx` copy, and `os.replace`.
2. The operator opens it in Excel on the Bloomberg workstation, **Refresh All**,
   waits, **Save**.
3. **Ramos reads it back** — `import_workbook()`, opening the file twice
   (`data_only=False` for "is there a formula", `data_only=True` for "what did
   it evaluate to", because with values only an uncalculated formula and an
   empty cell are both `None`), classifying five cell states, and storing
   per-field values behind per-value savepoints.
4. Every **Download Excel** click re-reads it first, unconditionally
   (`read_master_for_export`, six outcomes, none of which refuses the download).

Step 1 is not a button. It fires as a FastAPI background task from **eleven
mutating handlers** — every model save, every position edit — whenever the
active-model universe changes or the on-disk layout is stale. On one machine
this is free. Across a network it is the whole problem.

### The options

| | A. Ship the file to AWS | B. Run the export locally | C. Ship the *values*, not the file |
|---|---|---|---|
| What moves | The `.xlsx`, both ways | Model ids out, finished client workbook back | Universe out as JSON, readings back as JSON |
| Where the workbook lives | AWS (EBS or S3) | Workstation | **Workstation only** |
| Server needs openpyxl | yes | no | **no** |
| Upload parsing on the server | **yes — a zip of XML from a user** | no | no (validated JSON) |
| Round-trip problem | **yes, both directions** | no | no |
| Lost-update hazard | **yes** — the server may rewrite the master while the operator holds it | no | no |
| Bloomberg data at rest in AWS | file + values | values only | values only |
| Code required | upload/download route + version token | large — the workstation needs the database | 2 routes + a small agent |
| Operator effort per cycle | 2 manual steps | unchanged | **automatic** |

**Recommendation: C, staged behind an interim A′.**

**Option C — the local enrichment agent.** A small program on the Bloomberg
workstation, running the *existing* `ramos.enrichment.workbook` code unchanged:
pull the universe from Ramos over HTTPS, build/refresh the local workbook, wait
for the operator's Refresh All and Save, read it, POST the readings back. The
file never leaves the workstation; the server never needs openpyxl; there is no
upload endpoint parsing a zip of XML from a browser; and the round trip
disappears because the file only ever has one home — the machine that must open
it anyway. It is also the cleanest answer to the Bloomberg licensing question,
though not a complete one: the *values* still land in `security_enrichment` in
AWS, as they already do today, and only the file and its formulas stay local.
**That distinction is real but partial, and it is a question for your Bloomberg
representative rather than something this document can settle.**

**Interim A′ — download and upload through the admin screen.** Two controls on
the enrichment admin screen that already exists: *Download master* and *Upload
refreshed master*. The server keeps the file on `/var/lib/ramos/data`, keeps
writing it, keeps validating it, keeps the atomic save; only the transport
changes from "same disk" to "two clicks". Far less code, and it gets to AWS
sooner. Its two costs, both statable: the operator must remember to upload
(mitigated — the `Export Details` tab already reports the master's age, and the
admin screen already shows per-field freshness), and the lost-update hazard
needs a generation token written into the `Control` sheet so an upload built
from a stale download is refused rather than silently clobbering rows the server
added. There is already a `Control` sheet and a `stamped_version` reader to hang
that on.

They compose: the agent automates exactly what A′ does by hand.

**Option B is rejected.** Running the export locally means the workstation needs
the production database, which means either exposing Postgres or building a
second tunnel — both worse than the problem.

**Not chosen, per §17 of the brief. Nothing has been implemented.**

If A′ or A is chosen, the S3 rules in §19 of the brief apply — and **the
template no longer provides a bucket**. It did, and that sentence outlived the
resource: S3 was deferred out of phase 1 (see §11, and `deploy/aws/README.md`
§12), so a bucket with Block Public Access on all four settings, SSE-KMS with a
bucket key, versioning, a TLS-only policy, `BucketOwnerEnforced`, no website
hosting and lifecycle rules is a thing to **create**, not to find. Choosing A or
A′ therefore means restoring the bucket to the template first, together with the
`s3:PutObject` / `s3:ListBucket` / `kms:GenerateDataKey` grants on the
instance role the stack creates — and still never `s3:GetObject`.

The upload sequence itself is unchanged: upload → validate → atomic activate →
export pinned to the exact version, so a half-uploaded file is never consumed.

**One thing that gets simpler on Linux, worth knowing:** `WorkbookLocked`
becomes unreachable. It exists because Excel holds the file open on Windows and
`os.replace` raises `PermissionError`. Nothing on the EC2 instance opens the
workbook in Excel, so under A′ the sync can always publish. The code needs no
change; the outcome simply stops occurring.

---

## 10. Backups

**Primary: RDS automated backups**, 14-day retention, point-in-time recovery to
any second in the window, encrypted with the CMK, `DeletionProtection: true`,
`DeletionPolicy: Snapshot` on the resource. These operate at the storage layer,
so the RLS problem that dominates the Windows backup script **does not exist**
for them.

**Secondary: `backup-logical.sh`**, nightly by systemd timer, `pg_dump -Fc` to
S3. It exists for the one thing a snapshot cannot do: produce a file restorable
*anywhere* — a laptop, another account, another cloud, bare metal. An RDS
snapshot can only ever become another RDS instance in the same account.

It runs as **`ramosbackup`**, a separate system account, and that is a boundary
rather than tidiness. `ramos_backup` is a `BYPASSRLS` role: its credential reads
every tenant's rows unscoped, which is strictly more than the application itself
can do. Had it been readable by the `ramos` user — as the first version of this
design had it — the S3 permission split below would have been worth nothing: a
compromise of the web process would not have needed the backups at all, it would
have opened a direct unscoped connection and taken a *live* copy. `bootstrap.sh`
proves the boundary rather than assuming it, checking that `ramos` cannot read
`/var/lib/ramos-backups` and refusing to continue if it can.

The script carries the two hard-won rules from the Windows work:

- `ramos_backup` must have `BYPASSRLS`, because `FORCE` binds the owner too.
  The script detects the refusal and prints the `CREATE ROLE` that fixes it.
- **Never `--enable-row-security`.** It silences the error by dumping only the
  rows the connecting role can see — none, with no tenant scope — and exits
  zero. A file of the right shape with no client data, discovered at restore.

**And it verifies by counting rows — which took two attempts, and the first one
is instructive.** That version counted `TABLE DATA` entries in
`pg_restore --list` and required at least 40 of the 50 tables. It proves the
archive holds a *data-loading step* for 40 tables and nothing whatever about
rows, because pg_dump emits a `TABLE DATA` entry for an empty table too.
Measured on this machine: a dump that **pg_dump itself reported as failed** still
listed all 50. So the check would have passed the precise `--enable-row-security`
disaster the script spends fifteen lines warning about, logged
`verified: 50 tables with data`, and uploaded it.

It now decodes the archive and counts rows, for a table row-level security
actually governs — chosen live as the `FORCE`-RLS table with the most rows, and
counted **exactly** rather than from `reltuples`. That second detail was a real
defect too: `reltuples` is a planner estimate and freely stale, and on this
database `activity_event` estimates 2,462 rows while holding **zero**. Ordering
by it picked an empty witness, which made the whole check vacuous every night
while logging a reassuring line about it.

Verified end to end locally: the count matches exactly (118,436 and 30 on two
tables) and returns zero — and is refused — for a dump with the data excluded.

The uploaded object's size is confirmed with `list-objects-v2`, **not**
`head-object`: HeadObject has no IAM action of its own and is authorised by
`s3:GetObject`, which the instance deliberately does not have. Using it would
have meant either a backup reporting failure on every successful night, or
granting the instance read access to every tenant's data — and the second is the
trade nobody would have noticed being made.

**The instance role can `PutObject` and `ListBucket` and deliberately cannot
`GetObject` or `DeleteObject`.** An instance that can read its own backups is an
instance an attacker reads every tenant's data from without touching the
database; one that can delete them is a step from ransomware. Restores are
performed by an operator.

`scripts/backup.ps1` is **retained for the workstation** and **deprecated for
production** — see §13.

**No backup is real until a restore has produced matching row counts.** The
drill commands print at the end of every run. `--exit-on-error` on
`pg_restore` matters: without it, it reports every error and still exits zero.

---

## 11. Cost

Region **`us-east-2` (Ohio)** — see N3, which was revised. On-demand, USD, 730
hours. **Indicative: check the AWS Pricing Calculator before you create
anything, because these move.**

Two lines below have also changed with the deployment candidate, and the total
with them: the instance is **x86-64 `t3.medium`** rather than ARM `t4g.medium`,
and **there is no S3 bucket** in phase 1.

| Resource | Spec | Rate | Monthly |
|---|---|---|---|
| EC2 | `t3.medium`, on-demand, 730 h | $0.0416/h | **$30.37** |
| EBS root | 30 GB gp3 | $0.08/GB-mo | **$2.40** |
| Public IPv4 | 1 address, 730 h | $0.005/h | **$3.65** |
| RDS instance | `db.t4g.micro`, Single-AZ, 730 h | $0.016/h | **$11.68** |
| RDS storage | 20 GB gp3 | $0.115/GB-mo | **$2.30** |
| RDS backups | 14-day PITR; free up to the DB size (85 MB) | — | **$0.00** |
| KMS | 1 customer-managed key | $1.00/key-mo | **$1.00** |
| S3 | deferred to phase 2 — no bucket exists | — | **$0.00** |
| CloudWatch | 2 custom metrics, 4 alarms, ~1 GB logs | — | **$2.00** |
| SSM Parameter Store | 3 SecureString, standard tier | free | **$0.00** |
| Data transfer out | first 100 GB/mo free; this will not approach it | — | **$0.00** |
| | | **Total** | **~$53.40/month** |

`us-east-2` prices at parity with `us-east-1` for every line here, so the region
costs nothing. The **$5.84/month difference from the earlier figure is the
x86-64 instance**, and it is bought deliberately: every wheel in
`requirements-production.txt` publishes an aarch64 build, but none of them has
been run on aarch64 here. `t4g.medium` is a `--parameter-overrides` away once
the suite has passed on the instance. **No billable resource has been created**;
this is what the stack in `infrastructure.yaml` would cost once deployed.

Two levers, in the order worth pulling:

- A **1-year no-upfront Compute Savings Plan** takes roughly 28% off the EC2
  line, and a 1-year RDS Reserved Instance a similar share off the database —
  together about **$10/month**, for a commitment you are making anyway. Worth
  doing *after* a month of real running, not before: a savings plan is a
  commitment to a spend rate you have not yet measured.
- `t4g.small` instead of `medium` saves **$12/month** and is **not
  recommended**: 2 GB with two workers under a batch export is where the OOM
  lives, and the whole argument for RDS was not sharing memory with the
  database.

Not recommended at any price: removing the CMK ($1.00 for a key whose policy
can be edited to *deny*, which an AWS-managed key's cannot), or reducing backup
retention below 7 days.

Multi-AZ RDS would roughly double the database line, to about **$23/month**.
It buys automatic failover — availability — where PITR buys durability. Worth
it when someone can state what an hour of downtime costs; not before.

---

## 12. Development and production must not touch

The brief's §21, and the highest-value code change in this pass.

`Remove-Item Env:\DATABASE_URL` **does not** disconnect the suite from
production: it clears the shell override, and `config._load_dotenv` puts
`.env`'s string straight back on the first `import ramos`. `conftest.py` then
scopes the session to the **bootstrap tenant** — the real workspace — and
several modules create portfolios and call `cleanup.purge`, which force-deletes.

On one machine that mistake at least required typing a connection string.
With production on RDS, the production string is a hostname nobody types and
every developer machine can reach.

So `tests/dbguard.py` makes the suite state the property it needs — the target
must be **disposable** — and checks two facts that are true of every development
database and false of the production one:

1. the database is reachable only over loopback, and
2. `RAMOS_ENV` is not `production`.

It runs in `pytest_configure`, before collection, because collection itself
imports modules that open connections. Either check can be released with
`RAMOS_TEST_TARGET_IS_DISPOSABLE=1` — named for the assertion the operator is
making, not for the check being skipped. It is **fail-closed on ambiguity**: a
connection string with a host it cannot classify is refused, because a false
positive costs one environment variable and a false negative purges a client's
portfolios.

Verified both ways: the current repository configuration passes, and a simulated
RDS endpoint is refused with exit code 3 before a single test is collected.
`tests/test_db_guard.py` pins the rule over 32 cases, including the libpq
keyword form (`host=db.internal dbname=ramos`), which is the form an operator
copies out of a `pg_dump` invocation.

---

## 13. The old Windows files

**Nothing has been deleted.** Per §22 and §27 of the brief, classification only.

| File | Classification | Note |
|---|---|---|
| `scripts/start.ps1` | **Retain — local dev** | Still the way the app is run on a workstation. |
| `start.bat` | **Retain — local dev** | Same. |
| `scripts/set-hostname.ps1` | **Deprecated for production** | Replaced by a `sed` on `/etc/ramos/production.env`. Harmless; still edits the Windows tunnel config. |
| `scripts/backup.ps1` | **Retain — Bloomberg workstation** / **deprecated for production** | The workstation still holds the master workbooks, which are irreplaceable and not in RDS. Its `pg_dump` half becomes moot once the database is RDS. |
| `scripts/deploy-elevated.ps1` | **Deprecated for production** | Every step is Windows-specific. **Do not run it.** Retain as the record of what the role split and the ACLs were for — its SQL is still the correct role model. |
| `cloudflared/config.yml` | **Retain — local dev** | Windows paths, and the locally-managed tunnel model. Production no longer uses that model: the EC2 connector is remotely managed and reads `--token-file /etc/cloudflared/tunnel-token`, so the Linux ingress file that used to sit beside it under `deploy/aws/` was deleted rather than maintained. This file is workstation-only and is not a template for the Linux side. |
| `scripts/README.md` | **Retain** | The PS 5.1 BOM/ANSI rules still apply to the `.ps1` files that remain. |
| `logs/README.md` | **Deprecated for production** | NSSM wrote those files; systemd uses journald. |
| `docs/deployment.md` | **Retain — workstation guide** | §§10, 15 and the Norton section still apply to the Bloomberg PC. |
| NSSM / BitLocker / `icacls` / Task Scheduler instructions | **Deprecated for production** | Replaced per §3. BitLocker remains appropriate for the workstation. |

**Deletion requires your approval and is not proposed.** The strongest argument
for keeping `deploy-elevated.ps1` is that its database role model — `ramos_owner`
owns, `ramos_app` runs with `NOBYPASSRLS`, `ramos_backup` reads with it — is
unchanged by the move and is written out there more completely than anywhere
else.

**Norton** is no longer a deployment gate: it is not on the EC2 instance, and
`RAMOS_USE_OS_TRUSTSTORE=0` is correct there. The vendor-host exclusion stays
relevant only if the workstation itself still makes Unusual Whales calls.
Nothing disables it.

**BitLocker** is no longer the production encryption control and its absence
from EC2 is not a gap — EBS, RDS and S3 encryption replace it. It remains
appropriate for the workstation, which holds the master workbooks.

---

## 14. Migration sequence

Non-destructive throughout. **The local system stays as the rollback until AWS
is verified**, and nothing local is deleted.

1. Account posture (§4 of the brief) — MFA, CloudTrail, budget, region.
2. `aws cloudformation deploy` with `--no-execute-changeset`; read it; execute.
3. `bootstrap.sh` over SSM.
4. Database roles as the RDS master; **migrations as `ramos_owner`**.
5. Move the data:
   ```
   pg_dump  (local, as ramos_backup -- BYPASSRLS, no --enable-row-security)
   pg_restore --exit-on-error --no-owner --no-privileges  (to RDS as ramos_owner)
   ```
6. **Verify row counts table by table against the local database**, and verify
   RLS: 27 tables `relforcerowsecurity`, and `ramos_app` must be *refused* when
   it tries `ALTER TABLE ... NO FORCE ROW LEVEL SECURITY`. That negative test is
   the one the whole tenant-isolation design rests on.
7. SSM parameters and the hostname.
8. **Cloudflare Access first, then the tunnel** — in that order, and the obvious
   order is the wrong one. Creating the tunnel makes the application reachable
   by anyone who resolves the name, behind nothing but Ramos's own login, which
   has no MFA. Configuring Access afterwards leaves a window of however long it
   takes to get to the next step, on live client data. Then turn the three
   HTML-rewriting Cloudflare features off.
9. Start; loopback-only check; `/api/health`; external HTTPS; the `Host: wrong`
   421 check.
10. Migrate the Bloomberg workflow per §9 — **after** the rest is verified,
    because it is the only part needing new code.
11. Run for a period with the local system still intact.
12. Cut over DNS. Keep the local database untouched until a restore drill has
    passed on AWS.

---

## 15. Decisions still yours

**N1 — Bloomberg transport.** Option C (local agent), interim A′ (download/
upload), or A (S3 sync). Nothing is implemented until you choose. This is the
only one that needs new application code.

**N2 — `BYPASSRLS` on RDS. Answered by measurement, not by guessing.**
`deploy/aws/verify-rls-backup.sh` settles it against the real instance in one
command, and it is written to be impossible to satisfy dishonestly: it checks
the catalogue flag, then checks the role's *behaviour* on an unscoped
connection, then takes a real `pg_dump` and counts rows of a `FORCE`-RLS table
inside the archive. A dump that contains no protected rows fails, whatever its
exit code said.

Exit 0 → use `backup-logical.sh`. Exit 2 → use `aws rds start-export-task`,
which is storage-level and equally RLS-irrelevant; the script prints the exact
command. **Either way the primary backup is unaffected**, because RDS snapshots
and PITR operate below the SQL layer.

It never weakens `FORCE` RLS, never privileges `ramos_app`, and never passes
`--enable-row-security`.

**N3 — Region. REVISED. DECIDED: `us-east-2` (Ohio).**

It was `us-west-2`, on the reasoning that the users are in the United States and
the firm wanted the infrastructure in the western US. That reasoning was never
wrong; it was simply overtaken. **The account already has its VPC, its subnets,
its route table and its internet gateway in `us-east-2`**, and this deployment
now consumes that VPC rather than building its own. A `us-west-2` stack would
look for `vpc-0d832ea4ad3b12a65` in a region where it does not exist and fail on
the first parameter.

The two regions price at parity for every line in §11, so nothing was paid for
the change. Use `us-east-2` consistently for every production resource unless a
specific service is unavailable there — none of the services in
`infrastructure.yaml` is.

The template still contains no literal region (`${AWS::Region}` throughout), so
this remains a property of the deploy command rather than an edit — which is
exactly why the runbook now sets it in the shell **before** the first `aws`
call, rather than only on the deploy line:

```
export AWS_REGION=us-east-2
export AWS_DEFAULT_REGION=us-east-2
aws cloudformation deploy --region us-east-2 ...
```

**N4 — Cloudflare Access identity provider. DECIDED: Microsoft Entra ID.**
Every intended user already holds a company Microsoft account, so the firm's own
Conditional Access policy — MFA, device state, risk, location — becomes the
outer gate without any of it being reimplemented here. Not Google Workspace, and
**not one-time PIN as the primary method**: OTP is a possession check on a
mailbox and carries none of that policy. If the Entra configuration cannot be
completed, the answer is to fix it, not to fall back.

```
User → Entra ID (authentication + MFA) → Cloudflare Access → Tunnel
     → Ramos login → Ramos role/permissions → PostgreSQL RLS
```

`deploy/aws/README.md` §8 has the full procedure. Three things about it are
worth stating here because they are properties of the design rather than steps:

- **Single-tenant is the control that excludes arbitrary Microsoft accounts**,
  and it is set in the Entra app registration rather than in a Cloudflare rule
  that could be edited later. The Access email-domain rule sits on top of it as
  a second, independent refusal.
- **Access breaks exactly two routes**, and both were found by looking rather
  than by discovering them in production: `GET /api/health`, which an uptime
  monitor calls with no browser, and `/api/v1/*`, which Ramos API keys call.
  Both need their own path-scoped Access application — Bypass for the probe,
  Service Auth for the API. Every screen and `/login` are fine, because those
  are browser requests that have already been through Entra. MCP needs nothing:
  it is a local stdio process and never traverses the tunnel.
- **Ramos does nothing with the Entra identity, structurally rather than by
  configuration.** Access adds a `CF_Authorization` cookie and a
  `Cf-Access-Jwt-Assertion` header; no code path reads either. There is no SSO
  integration to disable, no header-trust setting and no auto-provisioning, so
  there is no way to reach a Ramos session without `pipeline.auth.login`
  verifying an Argon2id hash.

### The firm's two roles already exist

The Portfolio Manager / Advisor split needs **no change to Ramos**. It is the
existing `MEMBER` / `VIEWER` pair, and `test_firm_roles.py` pins the mapping so
a future permission edit cannot quietly move an advisor across the line.

| The firm says | Ramos role | Holds |
|---|---|---|
| Portfolio Manager | `MEMBER` | everything a viewer has, plus `PORTFOLIO_WRITE`, `SNAPSHOT_CREATE`, `REPORT_GENERATE`, `SCENARIO_RUN`, `OPTIMIZER_RUN`, `TRANSITION_WRITE`, `CLIENT_WRITE`, `SECURITY_ONBOARD` |
| Advisor | `VIEWER` | `PORTFOLIO_READ`, `CLIENT_READ`, `ANALYTICS_READ`, `REPORT_READ`, `MONITORING_READ`, **`WORKBOOK_EXPORT`** |

`WORKBOOK_EXPORT` is the permission split out of `PORTFOLIO_WRITE` in the
hardening pass precisely so an advisor could send a client a spreadsheet without
also being able to rewrite holdings and weights. It is the reason this mapping
needs no new work.

**Two limits to state plainly rather than let somebody discover.**

1. **Ramos has no per-model permissions.** `policy.decide` takes a permission
   and a *tenant*, never a portfolio id, and row-level security is keyed on the
   tenant. So "permitted models" means *every model in the workspace*. If the
   firm needs advisor A to see only client A's models, that does not exist and
   is not a configuration — it is a schema and policy change.
2. **An advisor at `VIEWER` cannot open Scenarios or Strategies.**
   `/models/{id}/scenarios` requires `SCENARIO_RUN` and
   `/models/{id}/strategies` requires `OPTIMIZER_RUN`, both member-tier, because
   this codebase bundles *viewing* a scenario with *running* one. Pre-existing,
   recorded in the hardening pass, and unchanged here. Splitting them into
   read/run pairs is a separate decision — and note that the `WORKBOOK_EXPORT`
   split is the worked example of how to do it.

**N5 — Multi-AZ. STILL OPEN, and explicitly not covered by the administrator
approval.** £11/month for automatic failover. The approval covered RDS; it said
nothing about availability, and this question was not put to them — so
`MultiAZ: false` in the template is a **proposed initial configuration**, not a
decision anyone has signed. Answerable only by someone who can price an hour of
downtime, or by a company policy that requires Multi-AZ regardless. Flipping it
later is an in-place modification, not a rebuild: the two database subnets in
two availability zones already exist for it.

**N6 — Bloomberg licensing.** Whether Bloomberg-derived values may be stored in
AWS at all. They already are stored in Postgres today and Postgres is what is
moving. A question for your Bloomberg representative, not for this document.

---

## 16. What did not change

No engine, formula, hash, window, convention or methodology moved. The
analytics, comparison, risk, alignment, scenario, deliverables, cockpit, stats
and export engines are untouched, as are the two analytical domains, the
adjustment-basis policy, and every figure on every screen.

The security posture is carried across intact: Argon2id, session-bound HMAC
CSRF, the fail-closed route inventory, `FORCE` RLS on 27 tables with `USING`
and `WITH CHECK`, the DB-backed login throttle, the timing-equalised login, no
CORS middleware, a strict CSP with no `unsafe-inline`, `WORKBOOK_EXPORT` split
out of `PORTFOLIO_WRITE`, and no default credential anywhere.

**No password reset and no MFA on Ramos itself** — both unchanged and both still
deliberate. Cloudflare Access (N4) is what puts MFA in front of the application
without building it, and is the reason MFA is now a configuration decision
rather than a development project.
