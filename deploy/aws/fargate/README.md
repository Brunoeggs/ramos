# Ramos on ECS/Fargate — candidate runbook

**Nothing here has been executed.** No AWS account has seen any of it. This is
the reviewable alternative to the EC2 deployment in `../README.md`; the firm's
AWS team decides which one ships, and until they do both remain intact.

The application is frozen at **`ramos-pre-aws-rc2`** (`be2082b8`). Containerizing
it required **no application change** — verified, not asserted:
`git diff ramos-pre-aws-rc2 -- services/analytics/src/` returns zero files.

---

## The architecture

```
Users → Microsoft Entra → Cloudflare Access → Cloudflare Tunnel
                                                    ↓
                                    ┌─── ECS Fargate task (awsvpc) ───┐
                                    │  cloudflared  ──127.0.0.1:8000──┼──→ ramos
                                    └─────────────────────────────────┘
                                                    ↓
                                          RDS PostgreSQL 17 (private)
```

**No load balancer, no target group, no listener, no public ingress.** The task
security group has no inbound rule at all. cloudflared dials *out*.

The loopback hop between the two containers is AWS's documented behaviour for
`awsvpc`, not an assumption:

> *"When a task is started with the `awsvpc` network mode, the Amazon ECS
> container agent creates an additional `pause` container… The agent then starts
> the rest of the containers in the task so that they share the network stack of
> the `pause` container. This means that all containers in a task are addressable
> by the IP addresses of the ENI, and they can communicate with each other over
> the `localhost` interface."*
>
> — [Amazon ECS Developer Guide, task networking with `awsvpc`](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task-networking-awsvpc.html)

## What this stack does and does not create

**Creates:** ECR repository · ECS cluster · task definition · service · execution
role · task role · three log groups · task security group · the two security-group
rules that let the task reach RDS · optionally EFS.

**Consumes by parameter, never creates:** VPC · subnets · RDS instance · KMS key ·
SNS topic · S3 backup bucket. Those belong to `../infrastructure.yaml`, which is
untouched.

---

## 1 · Build and push the image

```powershell
$ACCOUNT = "<account-id>"
$REGION  = "us-west-2"
$REPO    = "$ACCOUNT.dkr.ecr.$REGION.amazonaws.com/ramos"

aws ecr get-login-password --region $REGION |
    docker login --username AWS --password-stdin "$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"

# From the repository root. The build context is deny-by-default: see .dockerignore.
#
# --platform IS NOT OPTIONAL. `python:3.12-slim` is a multi-arch manifest and a
# plain `docker build` produces an image for whatever the BUILDER is. Build on
# an Apple Silicon laptop and you get arm64; the task definition's
# CpuArchitecture defaults to X86_64; the task then fails at start with an exec
# format error that reads as a broken image rather than a mismatched setting.
#
# The two halves must agree. Either:
#   --platform linux/amd64  with  CpuArchitecture=X86_64   (default)
#   --platform linux/arm64  with  CpuArchitecture=ARM64    (~20% cheaper)
docker build --platform linux/amd64 -t "${REPO}:$(git rev-parse --short HEAD)" .
docker push "${REPO}:$(git rev-parse --short HEAD)"

# The digest is what gets deployed. A tag can be moved; a digest cannot.
aws ecr describe-images --repository-name ramos --region $REGION `
  --image-ids imageTag=$(git rev-parse --short HEAD) `
  --query "imageDetails[0].imageDigest" --output text
```

**Before the first build, confirm the context is clean.** This working directory
contains `.env` with three live production secrets, four Bloomberg master
workbooks and a real client workbook. `.dockerignore` denies everything and
re-admits six paths; `test_container_build.py` simulates Docker's matcher against
the real tree to prove it. Run it if the ignore file is ever edited:

```
venv\Scripts\python.exe -m pytest services/analytics/tests/test_container_build.py -q
```

**Pin cloudflared too.** The stack refuses a tag — `CloudflaredImage` has an
`AllowedPattern` requiring `@sha256:` — because that container terminates the
entire inbound path.

```powershell
docker pull cloudflare/cloudflared:2026.1.0
docker inspect --format='{{index .RepoDigests 0}}' cloudflare/cloudflared:2026.1.0
```

## 2 · Store the secrets

Four, all as SecureString or Secrets Manager entries. **Never as `Environment`
in the task definition** — ECS resolves `secrets` after `environment`, so a name
declared in both silently takes the plaintext value and shows it in the console.

| Parameter | Contents |
|---|---|
| `RAMOS_SESSION_SECRET` | **One value shared by every task.** It signs CSRF tokens; per-task values reject each other's forms intermittently. Generate with `python -m ramos.jobs.bootstrap --secret`. |
| `DATABASE_URL` | The **runtime** role `ramos_app` (NOBYPASSRLS). Must carry `sslmode=verify-full&sslrootcert=/etc/ramos/rds-ca.pem`. |
| `UW_API_KEY` | The vendor key. |
| `TUNNEL_TOKEN` | The Cloudflare Tunnel token. |

**`RAMOS_BACKUP_URL` and `RAMOS_ADMIN_URL` must never reach the web task.**
`ramos_backup` holds `BYPASSRLS` and can read every tenant's rows.

The RDS CA bundle is **baked into the image** at `/etc/ramos/rds-ca.pem`. RDS
certificates chain to Amazon's own RDS PKI rather than a publicly trusted root,
so Debian's `ca-certificates` cannot verify them and omitting `sslrootcert` fails
every connection — closed, and reading to an operator as "the database is down".
On EC2 `bootstrap.sh` fetches it at boot; a Fargate task has no such step.

## 3 · Deploy the stack

```powershell
aws cloudformation deploy `
  --template-file deploy/aws/fargate/ecs.yaml `
  --stack-name ramos-fargate `
  --region us-west-2 `
  --capabilities CAPABILITY_NAMED_IAM `
  --parameter-overrides `
      VpcId=vpc-... `
      TaskSubnetIds=subnet-...,subnet-... `
      DatabaseSecurityGroupId=sg-... `
      EncryptionKeyArn=arn:aws:kms:... `
      PublicHostname=ramos.yourfirm.com `
      ImageDigest=sha256:... `
      CloudflaredImage=cloudflare/cloudflared@sha256:... `
      SessionSecretArn=... DatabaseUrlArn=... VendorApiKeyArn=... TunnelTokenArn=... `
  --no-execute-changeset
```

**Read the change set before executing it.** On a new stack every action should
be `Add` and every `Replacement` `null`.

---

## 4 · One-off administrative tasks

**None of these run in the web container.** Migrations at container start race
every other task and would need DDL rights the runtime role must not have.

Each runs as a one-off task from the same image with an overridden command and —
critically — **a different `DATABASE_URL`**.

### Migrations

```powershell
aws ecs run-task --cluster ramos-cluster --launch-type FARGATE `
  --task-definition ramos-migrate `
  --network-configuration "awsvpcConfiguration={subnets=[subnet-...],securityGroups=[sg-...],assignPublicIp=ENABLED}" `
  --overrides '{"containerOverrides":[{"name":"ramos","command":["python","-m","ramos.jobs.migrate"]}]}'
```

The task definition `ramos-migrate` is the same image with `DatabaseUrlArn`
pointing at **`ramos_owner`**, not `ramos_app`. Register it separately; do not
override the secret on the command line.

Migrations are idempotent — every one is written `IF NOT EXISTS` / `DROP … IF
EXISTS`, and the runner keeps no ledger — so running it twice is running it once.
Follow with `python -m ramos.jobs.seed`.

### First account

```
python -m ramos.jobs.bootstrap --email you@yourfirm.com
```

It prompts for a password twice with echo off and refuses a pipe. There is no
default credential anywhere in the source and a test asserts it.

### Emergency owner recovery

Same command, and it is **not** an ordinary password reset — see
[owner-recovery-runbook.md](../../../docs/owner-recovery-runbook.md). It grants
OWNER of the bootstrap workspace. Ordinary recovery is
`POST /admin/users/password` in the admin UI, which is audited and respects the
role hierarchy.

Under ECS this needs `run-task` with the owner role's `DATABASE_URL`, or an ECS
Exec session into a running task — but the running task has the *runtime* role,
which cannot change another user's password at the database level. Use a one-off
task.

### Backups

`pg_dump` cannot dump this database as an ordinary role: `FORCE ROW LEVEL
SECURITY` binds the owner too. It needs `ramos_backup` — `SELECT`-only with
`BYPASSRLS` — and that credential must never reach the web task.

**Do not "fix" the RLS error with `pg_dump --enable-row-security`.** It dumps
only the rows the connecting role can see, which with no tenant scope is none,
and exits **zero**. A backup file of the right shape containing no client data,
discovered at restore time.

RDS automated snapshots and PITR work below the SQL layer and are unaffected.
The logical dump exists for portability. Run it as a scheduled ECS task carrying
`postgresql-client-17` — **not** in the web image, which deliberately omits it.

---

## 5 · Health checks

`/api/health` returns **421** to `Host: localhost` and to an ALB target check
sending the target IP. The host check runs before routing, before identity,
before everything — deliberately, because everything downstream is built from a
host that would otherwise be accepted on the caller's word.

Measured against the frozen application:

```
Host: ramos.example.com   ->  200  {"status":"ok"}
Host: 10.0.1.23           ->  421  "This server does not answer to that address."
Host: localhost           ->  421  "This server does not answer to that address."
```

**The fix is not a wider allow-list.** `healthcheck.py` sends a Host taken from
`RAMOS_ALLOWED_HOSTS` itself, so the probe cannot drift from what the middleware
permits — they are the same value. It adds no route and no anonymous surface.

The probe opens a fresh connection to Postgres every time (there is no pool), so
it is a dependency check with real latency. `StartPeriod` is 60s and the interval
30s. An RDS blip will flip every task unhealthy at once; that is honest, and the
circuit breaker is what stops a redeploy loop.

## 6 · ECS Exec

**Off by default, and it cannot be turned on without giving up the read-only
root filesystem.** That is not a policy choice here; AWS does not support the
combination. From the ECS Exec considerations, verbatim:

> The SSM agent requires that the container file system can be written to in
> order to create the required directories and files. Therefore, making the
> root file system read-only using the `readonlyRootFilesystem` task definition
> parameter, or any other method, isn't supported.

The trap is that the unsupported pair is the one that *looks* most careful —
read-only root plus break-glass access — and nothing refuses it at deploy time.
The stack goes green and the shell fails during the incident it was enabled
for. So `EnableExecuteCommand` drives **both** fields: `true` turns Exec on and
drops `ReadonlyRootFilesystem` to false; `false` keeps the root filesystem
read-only and Exec off. There is no way to express the broken combination.

**None of the one-off procedures in §4 needs it.** Migrations, bootstrap and
owner recovery are `run-task` with a command override and their own database
role — none opens a shell. Exec is for diagnosis, so redeploy with it on, use
it, and turn it back off:

```powershell
# Turn it on for the duration of the investigation (this replaces the tasks).
aws cloudformation deploy --stack-name ramos-fargate --template-file ecs.yaml `
  --parameter-overrides EnableExecuteCommand=true <...the rest unchanged...>

aws ecs execute-command --cluster ramos-cluster --task <id> `
  --container ramos --interactive --command "/bin/sh"
```

The cluster configures **encrypted session logging** to `/ramos/ecs/exec` with
90-day retention, and the task role carries the three permissions that actually
make that work: the `ssmmessages` channel, `logs:CreateLogStream` /
`DescribeLogStreams` / `PutLogEvents` on that group, and **`kms:Decrypt` on the
shared CMK** — the container is what decrypts the session, and the execution
role's `kms:Decrypt` is a different grant for reading secrets. Without any of
them Exec fails to open a session while every other part of the task reports
healthy.

The image also has to carry `script` and `cat` for command output to reach the
log group. `cat` is in `python:3.12-slim`; **whether `script` is has not been
verified here** — no Docker daemon on this machine to check. See the open
questions below.

No SSH, no public administrative port, no bastion.

## 7 · Storage

**Option C — no EFS required.** Normal operation reads Bloomberg reference data
from the enrichment **snapshot in Postgres**; the workstation agent holds the
workbook. Nothing in the steady state needs a file to survive a task
replacement.

It does still need a *writable* one, and an earlier draft of this runbook said
otherwise. It claimed an unwritable data directory degrades gracefully because
`workbook.save()` turns every `OSError` into `WorkbookLocked`. Reading the code
settles it the other way: `path.parent.mkdir(...)` runs **before** the `try`
block that performs that conversion, and that conversion only ever wrapped
`os.replace`. An unwritable path therefore raises a bare `OSError`, which
nothing in the enrichment layer catches — two outer layers of broad
`except Exception` happen to contain it, so the operator sees
`(PermissionError)` rather than a 500, but the specific mechanism the claim
named does not exist.

So the deployment supplies a writable path rather than relying on a graceful
failure that was never implemented. With `EnableEfs=false` the data directory is
an **ephemeral volume**: writable, and discarded with the task. `/tmp` gets one
too — Starlette spools a multipart upload to a real temp file above 1 MiB, and
the A′ upload accepts up to 8 MiB.

Both are created in the image owned by `10001:10001` first. A volume whose
container path does not exist in the image is created root-owned, and the
container does not run as root.

**Option C + A′ — EFS required.** The A′ emergency workflow (download the master
from the admin screen, refresh it in Excel, upload it back) needs the file to
survive between those two clicks and to be the same file on every task.

Set `EnableEfs=true` only if A′ is to remain available. It is **not** needed to
migrate: the agent's first successful submission crosses the enrichment epoch and
the snapshot path takes over permanently.

**EFS pins the service to one subnet, and the template enforces it rather than
asking.** Mount targets are per availability zone and this stack creates one, in
the first subnet of `TaskSubnetIds`. A task placed anywhere else could not mount
the filesystem and would never start — so with `EnableEfs=true` the service's
`Subnets` collapses to `[!Select [0, TaskSubnetIds]]`. Single-AZ placement is
what a single mount target always meant; this makes it a placement the scheduler
cannot violate instead of a sentence an operator has to read. Without EFS the
full subnet list is used and the service spreads normally.

When enabled: one access point, `PosixUser 10001:10001` matching the image's
fixed uid, root directory mode `0700` — the per-workspace boundary row-level
security has no jurisdiction over — encrypted with the shared CMK, transit
encryption on, and NFS reachable only from the task security group.

## 8 · Observability

| Signal | Where |
|---|---|
| Application logs | `/ramos/ecs/app`, 30 days, KMS-encrypted |
| cloudflared logs | `/ramos/ecs/cloudflared`, 30 days |
| ECS Exec sessions | `/ramos/ecs/exec`, 90 days |
| CPU / memory / task count | Container Insights, enabled on the cluster |
| RDS CPU, storage, connections | the base stack's alarms, unchanged |

The application logs to stdout/stderr and writes no files, so `awslogs` picks it
up with no agent. That is the one part of the EC2 deployment that ports for free.

**A gap worth knowing:** the web application never calls `logging.basicConfig`,
so the root logger has no handler and `INFO` records fall through to
`lastResort`, which emits WARNING and above only. Warnings and errors reach
CloudWatch; the request-id-bearing INFO lines do not. Containerizing is the
natural moment to add an explicit log config — deliberately **not** done here,
because it would be an application change.

**What ECS does not give you for free:** systemd's `StartLimitBurst=5` refused to
restart a service that had failed five times in a minute. ECS restarts forever.
`DeploymentCircuitBreaker` with `Rollback: true` is what replaces it.

## 9 · Rollback

The image is deployed by digest, so rolling back is redeploying the previous
digest — exact, with no rebuild.

**`REASSIGN OWNED BY` remains one-way.** From the moment it runs, pointing
`DATABASE_URL` back at the old role fails every query: ownership was that role's
only source of privilege. The only rollback is a restore from a backup taken
before it.

**The enrichment epoch is also one-way.** The first snapshot activation
permanently closes the legacy read path for that workspace.

---

## Still to be answered by the AWS team

1. Is ECS/Fargate the standard, and is EC2 permitted?
2. Is ECR required?
3. Is direct task→RDS connectivity permitted? **Is RDS Proxy mandatory?** It
   multiplexes by default and does not pin on `set_config()`, which would leak
   one tenant's row-level-security scope into another's queries — silently, with
   no error. Session-mode pooling is safe; transaction-mode is not.
4. Is Cloudflare Tunnel permitted, and can a Fargate task make the outbound
   connection (443 + UDP 7844)?
5. Is an ALB mandatory even with Cloudflare Tunnel as ingress? It would add an
   in-VPC listener that does not exist today, and would make
   `RAMOS_CLIENT_IP_HEADER=cf-connecting-ip` a login-throttle bypass, because an
   ALB does not overwrite that header.
6. Is EFS permitted?
7. Which region, account and VPC? A shared VPC or our own?
8. Which secret store — SSM Parameter Store or Secrets Manager?
9. Public subnet with `assignPublicIp` (no NAT), or private subnet with a NAT
   Gateway at roughly ten times the cost for outbound-only traffic?
10. Is ECS Exec permitted, and must its session logging be enabled? Note that
    enabling it **requires giving up the read-only root filesystem** — AWS does
    not support the two together — so this is a security trade, not a switch.
    The stack ties them to one parameter so they cannot silently disagree.
11. Does the standard build pipeline pin `--platform`? The task definition's
    `CpuArchitecture` and the image's real architecture must match, and nothing
    at build or push time checks it — the mismatch surfaces as an exec format
    error at task start.

### Three things this candidate could not verify without a Docker daemon or an account

- **`script` in the image.** ECS Exec command logging needs `script` and `cat`
  present in the container for output to reach the log group. `cat` is in
  `python:3.12-slim`; `script` is in `util-linux`/`bsdutils` and is believed
  present in Debian's base layer, but it was not confirmed. If it is missing,
  Exec still works and its *output* is not logged — a silent gap in exactly the
  audit trail §6 exists to preserve. Check with
  `docker run --rm python:3.12-slim sh -c 'command -v script cat'`.
- **Volume ownership inheritance.** The image creates `/var/lib/ramos/data`
  owned `10001:10001` so the mounted volume has an owner to inherit. That is the
  documented behaviour for an empty volume over an existing image path; it was
  not observed here. If a task comes up unable to write its data directory, this
  is the first thing to check.
- **The `.dockerignore` simulation.** `test_container_build.py` matches patterns
  with Python's `fnmatch`, whose `*` crosses `/`, while Docker uses Go's
  `filepath.Match`, whose `*` does not. Every current rule was traced by hand
  under both and they agree, because the file re-admits each parent explicitly
  and then narrows. A future edit that abandons that idiom could make the
  simulation and real Docker disagree without the test noticing.
