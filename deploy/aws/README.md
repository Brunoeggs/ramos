# Ramos on AWS — the files, and the order to use them

The architecture, the reasoning and the cost are in
[docs/deployment-aws.md](../../docs/deployment-aws.md). This file is the runbook.

**Status: authored, reviewed, remediated against the real account's network, and
revised after administrator approval. Still not executed.** Nothing here has
been run against AWS. The shell scripts parse, the CloudFormation template
parses and its 22 resources all carry a type, every reference resolves, and
every file is pure ASCII — but that is a long way from "it works". Read the
change set before you execute it.

**What the remediation changed, because it changes what you have to do:**

| Was | Is now |
|---|---|
| Created its own `10.42.0.0/16` VPC | Deploys into the **existing** VPC — `VpcId` and `AppSubnetId` are required parameters |
| Put RDS in subnets it created inside that VPC | Creates **two new database subnets** in the existing VPC, on a route table with **no routes at all** |
| Created an IAM role and instance profile | **Creates them again** — see the note below the table. `ExistingInstanceProfileName` is gone |
| Created an S3 backup bucket | **Deferred, then restored.** RDS automated backups and PITR remain the primary mechanism and always were; the bucket is back for the *secondary*, portable `pg_dump` — with a lifecycle rule, versioning, TLS-only and a `PutObject`-only instance grant. §12 |
| `us-west-2` throughout | **`us-east-2`** |
| `InstanceType` and `UseArm` had to be changed together, with nothing enforcing it | `UseArm` is **gone**; the architecture is derived from `InstanceType` |
| `AlarmEmail` optional; empty silently produced a stack with no alarms | **Required** |

**Three of those were then revised again, and every reversal is deliberate.**

**IAM is created by this stack once more.** The remediation removed the role and
consumed an existing profile by name, because the operator had no IAM permission
and a refused `iam:CreateRole` rolls the whole stack back. Temporary
administrative access has since been granted, so that constraint is gone — and
with it gone, defining the role here is strictly better than clicking one
together: **the operator's administrative access is temporary, and the role's
permissions need to outlive it.** In version control they are reproducible,
diffable, and reviewable a year from now. In a console they are a screenshot.
This is also what answers the administrator's request for documentation of the
roles and policies created. See §1b. **The deploy command now requires
`--capabilities CAPABILITY_NAMED_IAM`; §2 says exactly why.**

**Cloudflare Access and Tunnel are APPROVED.** §8 and §9 are live steps, not
waiting ones. Production ingress is:

```
User -> Microsoft Entra ID -> Cloudflare Access -> Cloudflare edge
     -> Cloudflare Tunnel -> cloudflared on EC2 -> 127.0.0.1:8000 -> Ramos
```

**§11a survives that approval and is not a fallback.** SSM Session Manager port
forwarding is how you verify the application *before* the tunnel carries
traffic — §8 and §9 come after §11, deliberately, because a tunnel created first
makes the application reachable by anyone who resolves the name, behind nothing
but Ramos's own login, which has no MFA. It stays the administrative mechanism
afterwards. **The application security group has zero inbound rules before
Cloudflare and zero after it**; approval changes nothing about that, and §11a
still says why an inbound rule here is worse than it looks.

---

## The files

| File | What it is |
|---|---|
| `infrastructure.yaml` | CloudFormation: two database subnets, their route table, security groups, KMS key, **IAM role and instance profile**, RDS instance, EC2 instance, log group, alarms, **the logical-backup bucket**. **No VPC** — see the table above. |
| `bootstrap.sh` | First-boot provisioning of the instance. Idempotent; run it over SSM. |
| `ramos-secrets.service` | Oneshot unit that fetches secrets into tmpfs before the app starts. |
| `fetch-secrets.sh` | What that unit runs. SSM Parameter Store → `/run/ramos/env`. |
| `ramos.service` | The application, under systemd. Replaces the NSSM install. |
| `cloudflared.service` | The tunnel connector, under systemd, as an unprivileged user. Remotely-managed tunnel: `--token-file /etc/cloudflared/tunnel-token`. |
| `production.env.example` | The non-secret half of the configuration. |
| `cloudwatch-agent.json` | Ships syslog; publishes disk and memory. Strict JSON with no comment keys — see below. |
| `cloudwatch-agent.md` | Why that file is shaped as it is. It is a separate file because the reasoning used to live inside the JSON under a `"//"` key, and the CloudWatch agent rejected the configuration for it. Workstation reference; not shipped to the instance. |
| `backup-logical.sh` | The **secondary** backup: `pg_dump` → S3, for portability. What `ramos-backup.service` runs; see §12. |
| `ramos-backup.service` | Oneshot unit that runs it, as `ramosbackup`, under `flock`. **No `[Install]` section** — enable the timer, never this. |
| `ramos-backup.timer` | Nightly at 06:15 UTC, `Persistent=true`. Clear of both RDS windows; see the unit for why that time. |
| `verify-rls-backup.sh` | Proves a dump actually contains rows rather than an RLS-blanked shell. Run once, before trusting any of it. |

Two things are deliberately absent: there is no Docker image and no Terraform.
The application is a single Python process that owns one directory on disk;
containerising it would add an image registry and a volume mount to solve a
problem it does not have. CloudFormation over Terraform only because it needs
no state file and no extra tool.

---

## The order

**Nothing here is blocked on an approval any more.** EC2, RDS, S3, SSM, Secrets
Manager, CloudWatch, networking, Cloudflare Access, Cloudflare Tunnel,
`us-east-2` and the existing VPC are all approved, and the operator holds
temporary administrative access for the IAM role in §1b.

**§1a is still first, and it is a technical check rather than an approval.**
Administrative access does not tell you whether `172.31.252.0/23` is free, and
this repository cannot ask. Steps 2–4 build infrastructure; 5–7 need credentials;
**§11 is the first time anything serves and §11a is where you verify it — both
BEFORE §8 and §9**, so that the tunnel is never pointed at an application nobody
has checked. **Step 12 is the secondary logical backup and it is live**, but it
is last on purpose: RDS automated backups and PITR are on from the moment §2
completes, so a deployment that stops at §11b is already backed up.

The one ordering trap worth stating twice: **Access before the tunnel.** A
tunnel created first is a public hostname in front of an application defended by
nothing but its own login, which has no MFA.

### 1. Account posture — before any of this

Not optional and not automatable from here. See §4 of the architecture doc.
Root MFA on and root access keys deleted; an admin IAM identity with MFA;
CloudTrail on in all regions; a budget alarm.

### 1a. The network this deploys into — VERIFIED

**This step is done.** It was a set of checks; they were run in AWS CloudShell
against the account, and what follows is the result rather than an assumption.
The commands are kept because a re-run before provisioning costs seconds and the
account is not frozen.

```bash
export AWS_REGION=us-east-2
export AWS_DEFAULT_REGION=us-east-2

aws ec2 describe-vpcs --query 'Vpcs[].[VpcId,CidrBlock,IsDefault]' --output table
aws ec2 describe-subnets --filters Name=vpc-id,Values=<VpcId> \
  --query 'Subnets[].[SubnetId,CidrBlock,AvailabilityZone,MapPublicIpOnLaunch]' \
  --output table
```

What the account actually holds:

| | |
|---|---|
| Principal | `arn:aws:iam::<ACCOUNT_ID>:user/<developer>` — an IAM user with temporary administrative access. Redacted here on purpose: the account id is a global identifier usable in a cross-account trust or resource policy, and the username names a person. Both are in the operator's own record; neither is needed to read this runbook. |
| Region | `us-east-2` |
| VPC | `vpc-0d832ea4ad3b12a65`, `172.31.0.0/16`, available, **the default VPC** |
| Main route table | `rtb-012c41c539e781b48` — `172.31.0.0/16 → local`, `0.0.0.0/0 → igw-05c71855edc2a267a` |
| Security groups | `sg-088547b39c8b0c083` (default) and nothing else |
| EC2 instances | **0** |
| RDS instances | **0** |
| Availability zones | `us-east-2a`, `us-east-2b`, `us-east-2c` |

Existing subnets — **complete inventory**, which is what makes the CIDR question
answerable rather than merely plausible:

| Subnet | CIDR | AZ | Public IPv4 on launch |
|---|---|---|---|
| `subnet-0b2ce6af1b888e1e4` | `172.31.0.0/20` | us-east-2a | true |
| `subnet-0df4eaa300ed0282a` | `172.31.16.0/20` | us-east-2b | true |
| `subnet-07260078ae7ef3e14` | `172.31.32.0/20` | us-east-2c | true |

**`172.31.252.0/24` and `172.31.253.0/24` are VERIFIED UNUSED.** Three subnets
exist and they occupy `172.31.0.0` through `172.31.47.255`; everything above
that is free. The earlier reasoning for choosing the top of the range still
holds and is now belt to the braces rather than the argument: a default VPC
allocates consecutive `/20`s upward from the base, so AWS's own next block would
be `172.31.48.0/20`, and the two `/24`s sit as far from that growth as the `/16`
allows.

This was the one thing in the plan that was an assumption rather than a finding.
It is a finding now. Re-run `describe-subnets` before provisioning anyway — the
account is not frozen, and if a conflict ever did appear, both CIDRs are
parameters, so the fix is a `--parameter-overrides` value and not a template
edit.

#### The five read-only checks — four answered, one open

These were never approvals; they are facts about the account that no approval
settles. Four have now been read out of AWS. **One has not, and it is the one
that fails hardest.**

| # | Check | Status |
|---|---|---|
| 1 | `172.31.252.0/23` is unused | **VERIFIED.** The complete subnet inventory is three `/20`s ending at `172.31.47.255` |
| 2 | PostgreSQL 17 available in `us-east-2` | **VERIFIED.** 17.5–17.11 offered; the template now pins `17.11` |
| 3 | The deploying identity can create and use a KMS key | **OPEN.** See below |
| 4 | `AppSubnetId` is inside `vpc-0d832ea4ad3b12a65` | **VERIFIED.** `subnet-0b2ce6af1b888e1e4` appears in that VPC's own inventory |
| 5 | Both DB AZs exist and differ | **VERIFIED.** `us-east-2a/b/c` all exist; the plan uses `2b` and `2c` |

**Check 3 is the one still open, and no read-only command settles it.**
CloudFormation calls `kms:CreateKey`, `kms:CreateAlias`, `kms:PutKeyPolicy` and
`kms:TagResource` as the deploying identity, and there is no dry-run for a
permission — `--help` proves nothing, and `create-key` is a mutation, which this
phase does not do. Temporary administrative access almost certainly covers all
four; "almost certainly" is exactly what the earlier IAM assumption was, and it
cost a whole revision.

So it is settled at the change set instead, which is why the change set is
created and not executed. Confirm two things before executing:

```bash
aws sts get-caller-identity     # the granted identity, not a leftover profile
```

and that the change set lists `EncryptionKey` as an `Add`. A missing KMS
permission surfaces on execution, and `EncryptionKey` is created early — so it
fails before RDS has spent fifteen minutes, which is the good version of this
failure.

**Nothing here blocks the change set being created.** Creating one is read-only.

### 1b. The IAM role this stack creates — and what it may do

**Nothing to do in this step.** It is here so that what the stack creates is
written down before it is created, and so the inventory the administrator asked
for exists in advance rather than being reconstructed from a console afterwards.

`infrastructure.yaml` is the source of truth and the tests assert against it,
not against this section. Two IAM resources, both explicitly named so that an
inventory can name them too:

| Logical id | Type | Name |
|---|---|---|
| `InstanceRole` | `AWS::IAM::Role` | `ramos-instance` |
| `InstanceProfile` | `AWS::IAM::InstanceProfile` | `ramos-instance` |

The trust policy is the ordinary EC2 one — `ec2.amazonaws.com` may
`sts:AssumeRole`, and nothing else may.

**One AWS-managed policy:**

- `arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore`

This is what makes Session Manager work with no SSH key, no open port and no
bastion, and it is the only managed policy used. Writing an equivalent by hand
is how a console session stops working after an AWS-side API change.

**Be precise about what the S3 grant below is and is not.** This managed
policy's contents are AWS's, they change without this template changing, and
nothing here can read them — it is an ARN. AWS documents it as including scoped
`s3:GetObject` on the **AWS-owned** buckets the SSM agent distributes itself and
its patch baselines from. So no statement in this repository can claim "this
role touches no S3 anywhere".

The claim this repository *can* make, and the one the tests actually assert, is
the narrower true one: **the inline policies grant exactly three S3/KMS actions
against exactly one bucket of this firm's — `s3:PutObject` under one prefix,
`s3:ListBucket` under that same prefix, and the KMS pair that encrypts the
upload — and no other bucket of this firm's is reachable by this role.** The
grant used to be "none at all"; §12 is now live and that is the half that
changed. What did not change is that the role can neither read nor delete what
it writes.

**Three inline policies**, reproduced here as the administrator's record. The
`${...}` values are resolved by CloudFormation at deploy time; the KMS ARN is
this stack's own key, referenced with `!GetAtt` rather than pasted.

`read-own-secrets`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    { "Sid": "ReadOwnParameters",
      "Effect": "Allow",
      "Action": "ssm:GetParameter",
      "Resource": "arn:aws:ssm:us-east-2:<ACCOUNT_ID>:parameter/ramos/production/*" },
    { "Sid": "DecryptThoseParametersAndOnlyThroughSsm",
      "Effect": "Allow",
      "Action": "kms:Decrypt",
      "Resource": "<the stack's KmsKeyArn output>",
      "Condition": { "StringEquals": { "kms:ViaService": "ssm.us-east-2.amazonaws.com" } } }
  ]
}
```

`write-own-logs`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    { "Sid": "WriteOwnLogStreams",
      "Effect": "Allow",
      "Action": ["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"],
      "Resource": "arn:aws:logs:us-east-2:<ACCOUNT_ID>:log-group:/ramos/*" },
    { "Sid": "PublishOwnMetrics",
      "Effect": "Allow",
      "Action": "cloudwatch:PutMetricData",
      "Resource": "*",
      "Condition": { "StringEquals": { "cloudwatch:namespace": "ramos" } } }
  ]
}
```

`write-own-backups`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    { "Sid": "WriteOwnBackups",
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:AbortMultipartUpload"],
      "Resource": "arn:aws:s3:::ramos-backups-<ACCOUNT_ID>-us-east-2/postgres/*" },
    { "Sid": "ListOwnBackupPrefix",
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::ramos-backups-<ACCOUNT_ID>-us-east-2",
      "Condition": { "StringLike": { "s3:prefix": "postgres/*" } } },
    { "Sid": "EncryptBackupsWithTheStackKey",
      "Effect": "Allow",
      "Action": ["kms:GenerateDataKey", "kms:Decrypt"],
      "Resource": "<the stack's KmsKeyArn output>",
      "Condition": { "StringEquals": { "kms:ViaService": "s3.us-east-2.amazonaws.com" } } }
  ]
}
```

**Four actions against the backup bucket, traced from what
`backup-logical.sh` and the AWS CLI actually call, rather than from what a
backup normally needs.** The script makes two S3 calls of its own — `aws s3 cp`
(PutObject) and `aws s3api list-objects-v2` (ListBucket) — plus whatever S3
calls KMS for on the caller's behalf, plus the one call the CLI makes on its
own account, below. There is no fifth.

**`s3:AbortMultipartUpload` is cleanup of a FAILED upload, not deletion of a
completed backup**, and the distinction is the whole reason it is safe to grant.
It acts only on a multipart transfer that is still in progress: it discards the
parts of an upload that never finished, and it **has no effect whatever on an
object that exists**. Removing a finished archive needs `s3:DeleteObject` or
`s3:DeleteObjectVersion`, and neither is granted anywhere in this deployment.

It is needed because the dump is around 85 MB and `aws s3 cp` multiparts above
8 MB, so every night's upload is multipart and s3transfer aborts a failed one.
Without the action that abort is refused — and the cost is not a failed backup
reported as a success (the `cp` has already failed, the script's own
`die "upload failed"` still fires, and the local dump is kept). The cost is a
**second `AccessDenied` in the journal**, for `AbortMultipartUpload`, sitting
underneath the one that actually matters, sending an operator after the wrong
permission at the worst moment.

It is scoped to the **object** resource, `postgres/*`, beside `PutObject` —
deliberately not added to the bucket-level `ListBucket` statement, where it
would neither belong nor mean anything. The bucket's
`AbortIncompleteMultipartUpload` lifecycle rule still removes orphaned parts
after 7 days server-side, needing no permission at all; that remains the
backstop, and this makes the cleanup immediate and the journal honest.

**`s3:GetObject` is absent, and never belongs here, ever.** An instance that can
read its own backups is an instance an attacker reads every tenant's rows from
without touching the database. That is why the upload is confirmed by comparing
the **size** `list-objects-v2` returns against the local file, and not with
`head-object` — HeadObject has no IAM action of its own and is authorised by
`s3:GetObject`, so verifying that way would have meant either a backup that
reports failure every successful night, or granting that read access without
anyone noticing the trade. `s3:DeleteObject` is absent for the same shape of
reason one step further on: an instance that can delete its backups is a step
from ransomware.

**`kms:Decrypt` is in there and it is not a mistake.** `aws s3 cp` switches to
multipart above 8 MB and the dump is around 85 MB, so every upload is
multipart — and S3 SSE-KMS multipart requires the caller to hold `kms:Decrypt`
as well as `kms:GenerateDataKey`, because the data key is decrypted when the
parts are assembled. Granting only `GenerateDataKey` gives a backup that works
while the database is small and starts failing with `AccessDenied` part way
through an upload the night it is not.

It does **not** give the instance read access to the backups. KMS decrypts a
data key; it does not hand over an object. Reading a backup means first getting
it from S3, and `s3:GetObject` is absent — so there is no S3 call this role can
make that would produce ciphertext for this permission to act on. The
`kms:ViaService` condition is what keeps it that way: the key is usable only as
S3 acting for this role, never by this role directly, so it cannot be turned on
an EBS volume's data key or an RDS snapshot's.

**These three blocks are a record, not the source.** `infrastructure.yaml` is the
source, and `test_aws_ec2_rds_candidate.py` compares the actions and the
statement ids here against the actions and statement ids there — so a permission
added to the template and not to this section fails a test rather than quietly
making the administrator's inventory wrong.

Every `Resource` that *can* be scoped is scoped:

- `ssm:GetParameter` reaches this deployment's own prefix and not every
  parameter in the account — including not any other application's. **Singular
  only**: `ssm:GetParameters` was granted and never called, since
  `fetch-secrets.sh` reads one name at a time. Batching them later needs it
  back, and the allow-list test will say so.
- **This is a claim about the inline policies.** The role's effective
  permissions are their union with `AmazonSSMManagedInstanceCore`, whose
  contents are AWS's and are not visible from this repository — so the same
  caveat stated above for S3 applies to `ssm:GetParameter` too. Confirm against
  the account with `aws iam get-policy-version` if the distinction ever
  matters.
- `kms:Decrypt` names one key, this stack's, and **is further conditioned on
  being reached through SSM**. That condition is the half that matters: without
  it the role could use the key directly against everything else it protects —
  the EBS volume's data key, an RDS snapshot's, a future bucket's.
- `logs:*` is confined to `/ramos/*`, and **`logs:CreateLogGroup` is
  deliberately absent**: the group is created by the stack with a retention
  policy and a CMK, and a role that can create groups can create one with
  neither.
- `cloudwatch:PutMetricData` is the one `Resource: "*"`, because the API
  supports **no** resource-level permission — there is no metric ARN to name.
  The namespace condition is the only scoping AWS offers and it is applied.
  Said plainly rather than left looking like an oversight.

**What is deliberately absent — and it is absent rather than explicitly
denied:**

- **`AdministratorAccess`, IAM FullAccess, and any `iam:` or `sts:` action at
  all**, `iam:CreateRole`, `iam:CreatePolicy` and `iam:PassRole` included. The
  instance never calls IAM, and it cannot modify the role it runs under.
- **Any S3 action beyond the four named in `write-own-backups`.** No `s3:*`,
  no bucket-level configuration action, and no second bucket — in particular not
  the transit bucket of §4b, which is created by hand, granted a temporary read,
  and deleted in §4d.
- **`s3:GetObject`, ever.** An instance that can read its own backups is an
  instance an attacker reads every tenant's rows from without touching the
  database. That is why `backup-logical.sh` verifies its upload with
  `list-objects-v2` rather than `head-object`, which has no separate IAM action
  and is authorised by `s3:GetObject`. Note that `kms:Decrypt` **is** granted,
  scoped `kms:ViaService: s3...`, and does not undo this: it decrypts a data key
  during a multipart upload, and with no `s3:GetObject` there is no S3 call this
  role can make that would produce ciphertext for it to act on.
- **`s3:DeleteObject` and `s3:DeleteObjectVersion`, ever.** An instance that can
  delete its backups is a step from ransomware. Bucket versioning is the second
  half of that, against the credentials that *can* delete.
- **`secretsmanager:*`.** Secrets Manager is approved and is still not here. The
  one secret it holds is the RDS master password, and the instance never reads
  it — you do, once, from your own workstation, in step 5. Granting the runtime
  role `GetSecretValue` would hand the internet-facing process the credential
  that can rewrite every table it is forbidden to touch.
- **Any long-lived access key.** There is no `AWS::IAM::User` and no
  `AWS::IAM::AccessKey` in the template and there must never be one. The
  instance gets short-lived credentials from the instance profile over IMDSv2;
  a permanent key is a credential that sits on disk, outlives the instance, and
  appears in no rotation anybody runs.

An explicit `Deny` for those was considered and rejected. A `Deny` on a role
that grants nothing of the kind reads as a control and defends nothing the
absence does not already defend. What makes the absence a control rather than an
oversight is that four tests assert it.

### 2. Deploy the infrastructure

**Region: `us-east-2`.** This is the account's region, and it replaces the
`us-west-2` this runbook used to name — a stale assumption that would have put
the stack where the VPC above does not exist. The template contains no literal
region: every ARN is built from `${AWS::Region}`, so the region is a property of
this command and of every `aws` command after it. Set it once in your shell so a
later command cannot land a resource somewhere else:

```bash
export AWS_REGION=us-east-2
export AWS_DEFAULT_REGION=us-east-2
```

```bash
aws cloudformation deploy \
  --template-file deploy/aws/infrastructure.yaml \
  --stack-name ramos-production \
  --region us-east-2 \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides \
      VpcId=vpc-0d832ea4ad3b12a65 \
      AppSubnetId=subnet-0b2ce6af1b888e1e4 \
      DbSubnetACidr=172.31.252.0/24 \
      DbSubnetAAz=us-east-2b \
      DbSubnetBCidr=172.31.253.0/24 \
      DbSubnetBAz=us-east-2c \
      InstanceType=t3.medium \
      AlarmEmail=<YOUR ALARM ADDRESS> \
  --no-execute-changeset          # CREATES THE CHANGE SET. DOES NOT RUN IT.
```

**The engine version is settled and pinned.** This step used to be a check;
`describe-db-engine-versions` was run against this account in `us-east-2` and
returned **17.5, 17.6, 17.7, 17.8, 17.9, 17.10 and 17.11**, so the template now
says `EngineVersion: "17.11"` rather than `"17"`.

17.11 is the newest available **and** is exactly what the development machine
runs — which means the 13 migrations, the 32 `FORCE ROW LEVEL SECURITY` tables,
`ramos_tenant()` and every policy in this system are proven against this precise
server version, rather than against whichever minor RDS would have picked as its
own default. Pinning also clears `cfn-lint`'s W3691, which fired on the bare
major and turned out to be a blanket rule about major-only strings (every
postgres major, 9 through 17, is on that list).

**The one thing the pin costs.** `AutoMinorVersionUpgrade: true` is unchanged,
so RDS may move the instance to a newer minor during its maintenance window and
this line will then disagree with the running server. That drift is expected and
harmless — CloudFormation reads `EngineVersion` on create and on an explicit
update, not continuously — but a later `cloudformation deploy` with this line
untouched would try to move the instance *back*. Update the line when you notice
the drift.

`EngineVersion` is deliberately **not** a parameter: an operator who can change
the database version from the command line is one `--parameter-overrides` typo
away from an in-place major upgrade, and it is the one property here where the
wrong value is unrecoverable rather than merely wrong.

**`--capabilities CAPABILITY_NAMED_IAM` is back, intentionally, and it is worth
knowing exactly what it is and is not.**

The previous revision had no capability flag at all, because the template
created no IAM resource. It creates two again — `InstanceRole` and
`InstanceProfile`, §1b — now that the operator holds temporary administrative
access, so a flag is required.

**Why the wider `NAMED_IAM` rather than plain `CAPABILITY_IAM`.** Both are
acknowledgements, not grants: neither gives the deploying identity a single
permission it did not already have, and CloudFormation refuses the stack without
the right one purely so that nobody creates IAM resources by accident.
`CAPABILITY_IAM` covers IAM resources whose names CloudFormation generates;
`CAPABILITY_NAMED_IAM` is required the moment you name one yourself. This
template names both, and that is the deliberate half: the administrator asked
for an inventory of what was created, and **`ramos-instance` is an answer while
`ramos-production-InstanceRole-1QK2J9XYZABC` is a thing you have to go and look
up**. The trade is a wider acknowledgement in the deploy command against a role
that can be named, found, audited and reasoned about a year from now, and it is
taken knowingly.

**What it does not license.** If a change set ever shows an IAM resource you did
not expect — a second role, a user, an access key, a policy naming an action
outside §1b — the flag is not the reason it is there and adding a flag is never
the fix. Read the change set. That is what `--no-execute-changeset` is for.

`AlarmEmail` has no default and no placeholder that would pass — substitute a
real address or the deploy fails validation, which is the intent.

**On the availability zones, because the approved plan is deliberately not what
this section used to advise.** `DbSubnetBAz` must differ from `DbSubnetAAz` — an
RDS DB subnet group needs two zones even for a Single-AZ instance, and RDS
refuses the group if both subnets share one. That part is unchanged.

What changed is the rest. This used to say *match `DbSubnetAAz` to
`AppSubnetId`'s zone*, for same-zone EC2-to-RDS. The approved plan puts the
instance in **us-east-2a** and both database subnets in **us-east-2b** and
**us-east-2c** — so every database round trip is cross-AZ, by choice.

State the cost rather than argue it, since the choice is deliberate: inter-AZ
traffic is billed both directions and adds roughly a millisecond per round trip
against same-zone. On a 101 MB database this is cents a month, and the latency
matters only on the pages that issue many sequential queries. What it buys is
that the database's two zones are both distinct from the application's, so no
single zone failure takes out the instance *and* the subnet a Multi-AZ standby
would move into. If the latency ever shows up on the cockpit or Stats screens,
the fix is a new DB subnet in `us-east-2a` and a subnet-group change — not a
rebuild.

`InstanceType` is the **only** architecture control. There is no `UseArm`
parameter any more; `t3.*` gets the x86-64 AMI and `t4g.*` gets the arm64 one,
decided from this one value. The pair that used to have to agree cannot
disagree, because there is no longer a pair.

Then execute the change set from the console once you have read it. **Confirm
the subscription email AWS sends**, or the alarms exist, are wired to the topic,
and deliver nothing:

```bash
aws sns list-subscriptions-by-topic --topic-arn <AlarmTopicArn>
```

`"PendingConfirmation"` where a subscription ARN should be means nobody clicked.

Note the outputs — `DatabaseEndpoint`, `DatabaseMasterSecretArn`, `InstanceId`,
`KmsKeyArn`, `AlarmTopicArn`, `DatabaseSubnetIds`. There is no
`BackupBucketName`; there is no bucket.

**If the stack rolls back**, read the first failure event, not the last: every
event after it says `ROLLBACK_IN_PROGRESS` and none of them is the cause. One
resource here has `DeletionPolicy: Retain` — the KMS key — so a failed attempt
leaves an orphaned key at about $1/month. Its alias does *not* survive, so a
retry collides with nothing and is safe to run; delete the orphan when you are
done.

### 3. Get onto the instance

```bash
aws ssm start-session --target <InstanceId>
```

No SSH key, no open port, no bastion. If this does not work the instance role
or the SSM agent is the problem — do **not** open port 22 to make progress.

### 4. Transfer the application, then provision it

**There is no git remote to clone from.** This step used to say
`git clone <your remote> /opt/ramos`, and that instruction could never be
executed: Ramos lives on the Bloomberg workstation and nowhere else. The
instance also has no SSH, no inbound rule and no public path, so `scp` is out
too, and the EC2 instance role deliberately holds **no S3 permission at all**,
so it cannot simply pull from a bucket under its own credentials.

What follows is what the first real deployment actually did: build a
deterministic artifact from a commit, move it through a **temporary private S3
transit bucket**, verify it by hash before extracting, and take the temporary
permission away again.

#### 4a. Build the artifact (on the workstation)

```bash
COMMIT=$(git rev-parse --short HEAD)
ARTIFACT="ramos-ec2-app-${COMMIT}.tar.gz"

git archive --format=tar.gz --prefix=ramos/ "$COMMIT" -- \
    requirements-production.txt \
    services/analytics/pyproject.toml \
    services/analytics/src \
    docs/architecture.html \
    docs/uw-api-findings.md \
    deploy/aws/bootstrap.sh \
    deploy/aws/fetch-secrets.sh \
    deploy/aws/ramos.service \
    deploy/aws/ramos-secrets.service \
    deploy/aws/ramos-backup.service \
    deploy/aws/ramos-backup.timer \
    deploy/aws/cloudflared.service \
    deploy/aws/cloudwatch-agent.json \
    deploy/aws/production.env.example \
    deploy/aws/backup-logical.sh \
    deploy/aws/verify-rls-backup.sh \
  > "$ARTIFACT"

sha256sum "$ARTIFACT" | tee "${ARTIFACT}.sha256"
```

**`git archive` rather than zipping the working directory, and the reason is
not tidiness.** It emits TRACKED files only, so the exclusion of `.env` (real
`UW_API_KEY`, `DATABASE_URL`, `RAMOS_SESSION_SECRET`), of
`data/master_bloomberg_enrichment.*.xlsx` (the Bloomberg workbook itself), of
`venv/`, `node_modules/` and `shots/` is **structural** — there is no exclusion
list to maintain or to get wrong on a tired evening. It is also deterministic:
every mtime comes from the commit, so the same commit produces the same bytes
and therefore the same SHA-256 on any machine.

**`--prefix=ramos/`** is what makes the archive extract to `/opt/ramos` in one
step, and stops it being a tar bomb.

**What is deliberately NOT in the list**, so nobody adds it back without a
reason:

| Left out | Why |
|---|---|
| `services/analytics/tests/` | Never imported at runtime; `packages.find` reads `src` only |
| `scripts/` | Windows PowerShell and Node dev tooling |
| `deploy/aws/README.md`, `infrastructure.yaml` | `bootstrap.sh` reads neither, and it `chmod 644`s the whole tree — so anything here is readable by the `ramos` user the internet-facing app runs as. These two carry the VPC id, the subnet CIDRs, the KMS key policy and the IAM permission boundary |
| the rest of `docs/` | Only `architecture.html` and `uw-api-findings.md` are served by live routes |
| `deploy/aws/fargate/` | A separate, frozen candidate. Not this deployment path |
| `Dockerfile`, `package.json`, `start.bat`, `CLAUDE.md` | Not read on this host |

`docs/architecture.html` and `docs/uw-api-findings.md` are **not**
documentation here — they are runtime dependencies. `REPO_ROOT` is
`parents[4]` from `config.py` and two authenticated routes read out of
`REPO_ROOT/"docs"`. The repository shape is load-bearing: `config.py` must land
at `/opt/ramos/services/analytics/src/ramos/config.py` with `/opt/ramos/docs/`
beside it.

#### 4b. Stage it in a temporary private transit bucket

Upload from CloudShell (Actions -> Upload file puts it in your home directory).
**The bucket is temporary, private, and deleted in 4d.**

```bash
export AWS_REGION=us-east-2
export AWS_DEFAULT_REGION=us-east-2
BUCKET="ramos-transit-$(date +%s)"          # any unused name; it does not persist

aws s3api create-bucket --bucket "$BUCKET" \
  --region us-east-2 --create-bucket-configuration LocationConstraint=us-east-2

# All four Block Public Access settings, before anything is put in it.
aws s3api put-public-access-block --bucket "$BUCKET" \
  --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

aws s3 cp "$ARTIFACT" "s3://$BUCKET/" --sse aws:kms
aws s3 cp "${ARTIFACT}.sha256" "s3://$BUCKET/"
```

**No bucket policy, no ACL, no presigned URL published anywhere.** The artifact
is never public for an instant, and it carries no secret in the first place —
`4a` is what guarantees that.

Then grant the instance role read access to **exactly these two objects**, for
as long as the transfer takes:

```bash
cat > /tmp/transit.json <<JSON
{ "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": "s3:GetObject",
    "Resource": [
      "arn:aws:s3:::${BUCKET}/${ARTIFACT}",
      "arn:aws:s3:::${BUCKET}/${ARTIFACT}.sha256"
    ]
  }]
}
JSON

aws iam put-role-policy --role-name ramos-instance \
  --policy-name ramos-transit-read --policy-document file:///tmp/transit.json
```

**Object ARNs, not the bucket.** Not `s3:*`, not `${BUCKET}/*`, not
`s3:ListBucket`. The standing role is built with no S3 permission whatsoever
and this is the one deliberate, named, temporary exception to that — which is
why 4d takes it away again rather than leaving it to be noticed later.

#### 4c. Download, verify, extract, provision (in the SSM session)

```bash
sudo -i
cd /tmp
aws s3 cp "s3://<BUCKET>/<ARTIFACT>" .
aws s3 cp "s3://<BUCKET>/<ARTIFACT>.sha256" .

sha256sum -c "<ARTIFACT>.sha256"        # STOP HERE if this does not say OK
```

**Do not extract an artifact whose hash you have not checked.** The check is
the only thing standing between a truncated or altered upload and a silently
wrong deployment; `sha256sum -c` exits non-zero and prints `FAILED`, so a
failure cannot be mistaken for success.

```bash
tar xzf "<ARTIFACT>" -C /opt          # --prefix=ramos/ makes this /opt/ramos
rm -f "<ARTIFACT>" "<ARTIFACT>.sha256"

test -f /opt/ramos/services/analytics/src/ramos/config.py   # the shape is load-bearing
bash /opt/ramos/deploy/aws/bootstrap.sh
```

`bootstrap.sh` normalizes ownership and permissions across the tree itself
(`chown -R root:root`, then `chmod`), so it does not matter which user
extracted the archive. It stops before anything can serve, on purpose, and
prints the four things that need a human.

#### 4d. Revoke the temporary permission and delete the bucket

**Do this now, not later.** A transit bucket nobody deleted is an artifact
store nobody is watching, and a role permission nobody removed is a standing
grant that the next reviewer has to work out the reason for.

```bash
aws iam delete-role-policy --role-name ramos-instance --policy-name ramos-transit-read
aws s3 rm "s3://$BUCKET" --recursive
aws s3 rb "s3://$BUCKET"

# Confirm the exception is gone -- expect an empty list.
aws iam list-role-policies --role-name ramos-instance
```

The instance role is now back to exactly what `infrastructure.yaml` defines:
`AmazonSSMManagedInstanceCore`, its own SSM parameters, `kms:Decrypt` through
SSM, its own log group and metric namespace, and — since §12 — `s3:PutObject`,
`s3:AbortMultipartUpload` and a prefix-scoped `s3:ListBucket` on the
logical-backup bucket alone.

**That last clause used to read "No S3, of anything", and it was true until the
backup phase landed.** What has not changed, and is the part worth checking here,
is that the transit grant is *temporary and different*: it was `s3:GetObject` on
two named object ARNs in a throwaway bucket, and the standing role has no
`GetObject` anywhere, on any bucket, including the backup one. `list-role-policies`
above should show **nothing** — the standing permissions are inline on the role
from the template, not attached by this step.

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

**Three roles, and migration 014 does not make it four.** 014 closes a
tenant-isolation hole in `api_key` and was first written as a `SECURITY DEFINER`
locator owned by a dedicated `NOLOGIN BYPASSRLS` role. That was rejected for the
reason immediately above — it would have made this deployment depend on a
privilege RDS may not let anyone assign. It now uses a SELECT-only row-level
policy keyed on a session setting instead: **no new role, no `BYPASSRLS`, no
`SECURITY DEFINER`, no `GRANT`, and nothing to do here beyond running the
migrations below.** `ramos_app` stays `NOBYPASSRLS`.

**`ramos_app` must exist before you run the migrations.** It is the role the
probe policy is granted to, and 014 **refuses to substitute `ramos_owner`** for
it: run the migrations first and you get
`ERROR: role ramos_app does not exist, and migration 014 refuses to substitute
ramos_owner for it`. That is the migration failing closed rather than attaching
a one-row `api_key` window to the role that owns every table. Create all three
roles, then migrate. **§10a is the blocking check that this came out right, and
it runs before anything starts.**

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

> **CLOUDFLARE ACCESS AND CLOUDFLARE TUNNEL ARE APPROVED.** This section and §9
> are live steps. Production ingress is:
>
> ```
> User -> Microsoft Entra ID -> Cloudflare Access -> Cloudflare edge
>      -> Cloudflare Tunnel -> cloudflared on EC2 -> 127.0.0.1:8000 -> Ramos
> ```
>
> **Approval changed the schedule, not the design.** The application security
> group still has ZERO inbound rules — before Cloudflare and after it — and
> uvicorn still binds `127.0.0.1`. The tunnel is an OUTBOUND connection
> cloudflared opens; nothing listens, and nothing about having a tunnel makes an
> inbound rule appropriate. §11a still says why one would be worse than it looks.
>
> **Do this section before §9, and do §11 before either.** The obvious order is
> wrong twice over: a tunnel created before Access exists makes the application
> reachable by anyone who resolves the name, behind nothing but Ramos's own
> login, which has no MFA — and a tunnel pointed at an application nobody has
> verified is two problems arriving as one. Bring it up and check it over SSM
> port forwarding first (§11, §11a), then Access, then the tunnel.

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

> **Approved, and still last.** Do not run these commands until Cloudflare
> Access exists with the Entra policy above and the application has been
> verified over SSM port forwarding (§11a). Creating the tunnel first makes the
> application reachable by anyone who resolves the name, behind nothing but
> Ramos's own login, which has no MFA. Approval removed the wait, not the order.

**This is a REMOTELY-MANAGED tunnel.** Cloudflare holds the tunnel's ingress
rules and its DNS route in the dashboard; this host runs a connector and
nothing else. There is no `/etc/cloudflared/config.yml`, no `credentials-file`,
no tunnel UUID and no `<uuid>.json` on the instance, and none of them is in
this repository.

> **This replaced a locally-managed model, and the two are one flag apart.**
> The repository previously shipped `deploy/aws/cloudflared-config.yml` with a
> `credentials-file:` line and a unit reading
> `--config /etc/cloudflared/config.yml tunnel run`. Production was corrected
> to the token model during deployment and the repository was not, so for
> several releases the artifact carried a unit that contradicted the running
> one. Both halves are reconciled now. If you find a `config.yml` or a
> `<uuid>.json` under `/etc/cloudflared` on any host, it is a leftover of the
> old model — **do not restore it, and do not point the unit back at it.**

#### 9a. Create the tunnel in the dashboard

In **Zero Trust → Networks → Tunnels**, create a tunnel, then add a public
hostname routing `rcgplatform.com` to `http://localhost:8000`. Cloudflare
creates the DNS record itself. Copy the connector token it shows you.

#### 9b. Provision the token on the instance — THE ONE MANUAL SECRET

```bash
# On the instance, over SSM. bootstrap.sh created /etc/cloudflared as
# 0750 root:cloudflared and deliberately did NOT create this file.
sudo install -m 0640 -o root -g cloudflared /dev/null /etc/cloudflared/tunnel-token

# Paste it at a no-echo prompt. `read -rs` keeps it out of the shell history --
# only the `read` line is recorded, not what you type into it -- and `printf` is
# a shell builtin, so the value never becomes an argv for `ps` to show.
read -rsp 'Cloudflare tunnel token: ' TOKEN && echo
printf '%s' "$TOKEN" | sudo tee /etc/cloudflared/tunnel-token >/dev/null
unset TOKEN
history -c

# Read the state back rather than trusting the commands above.
stat -c '%a %U %G' /etc/cloudflared/tunnel-token   # MUST be: 640 root cloudflared
sudo -u cloudflared test -r /etc/cloudflared/tunnel-token && echo "connector can read it"
sudo -u ramos cat /etc/cloudflared/tunnel-token    # MUST be: Permission denied
```

**The token is a bearer credential for the public hostname.** Anything holding
it can serve traffic for `rcgplatform.com`.

| | |
|---|---|
| In Git | **No.** Never. Not in any branch, not in any example file. |
| In a release artifact | **No.** `git archive` ships tracked files and this is not one. |
| In SSM Parameter Store | **No.** One instance role is shared by every OS user, so anything under `/ramos/production/*` is readable by the `ramos` user — see §12a for the same argument about the backup credential. |
| Created by `bootstrap.sh` | **No.** It reports the file's state and refuses to write it. |
| Owner / mode | `root:cloudflared`, `0640`. Root owns it so the connector cannot rewrite its own credential. |
| Survives an app update | **Yes, and it must.** Extracting a release over `/opt/ramos` does not reach `/etc/cloudflared`. Nothing in §"Updating" touches it. **Never add a step that does.** |
| Rotation | Revoke in the dashboard, then repeat 9b and `systemctl restart cloudflared`. |

**Reinstalling `cloudflared.service` requires the token to already be there.**
The unit has no fallback: there is no `config.yml` path to degrade to, and
adding one would be restoring the architecture this replaced.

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

### 10a. BLOCKING PRE-START CHECK — the api_key policies

**Run this before §11. If any line disagrees, DO NOT START RAMOS.**

Migration 014 is what stops an unscoped connection reading every workspace's API
keys — 1,977 rows across 466 tenants, measured on production before the repair.
It is a pair of row-level policies, and every one of the properties below is load
bearing: a policy that is present but attached to the wrong role, or that reads
`FOR ALL` instead of `FOR SELECT`, is a hole that looks exactly like a repair.
Nothing in the application checks this at startup, so this is the check.

```bash
sudo -u ramos env DATABASE_URL='...ramos_app...' /opt/ramos/venv/bin/python - <<'PY'
import os, psycopg
ok = True
def need(label, got, want):
    global ok
    good = got == want
    ok = ok and good
    print(f"{'PASS' if good else 'FAIL'}  {label}: {got!r}" + ("" if good else f"  expected {want!r}"))

with psycopg.connect(os.environ["DATABASE_URL"]) as c:
    pol = {r[0]: r[1:] for r in c.execute(
        "SELECT polname, polcmd, coalesce(polroles::regrole[]::text[], '{}'),"
        "       pg_get_expr(polqual, polrelid), pg_get_expr(polwithcheck, polrelid)"
        "  FROM pg_policy WHERE polrelid = 'api_key'::regclass").fetchall()}
    need("policies present", sorted(pol), ["api_key_authn_probe", "api_key_tenant_scope"])
    if "api_key_tenant_scope" in pol:
        cmd, roles, qual, chk = pol["api_key_tenant_scope"]
        need("tenant policy USING", " ".join(qual.split()), "(tenant_id = ramos_tenant())")
        need("tenant policy WITH CHECK", " ".join(chk.split()), "(tenant_id = ramos_tenant())")
    if "api_key_authn_probe" in pol:
        cmd, roles, qual, chk = pol["api_key_authn_probe"]
        need("probe command is SELECT", cmd, "r")
        need("probe roles", roles, ["ramos_app"])
        need("probe has no WITH CHECK", chk, None)
    need("RLS enabled and FORCED", c.execute(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class"
        " WHERE oid = 'api_key'::regclass").fetchone(), (True, True))
    need("ramos_app is NOBYPASSRLS", c.execute(
        "SELECT rolbypassrls FROM pg_roles WHERE rolname = 'ramos_app'").fetchone(), (False,))
    need("unscoped read sees no key", c.execute(
        "SELECT count(*) FROM api_key").fetchone(), (0,))

print("\n" + ("ALL CHECKS PASSED - safe to start" if ok
              else "*** DO NOT START RAMOS - see the FAIL lines above ***"))
raise SystemExit(0 if ok else 1)
PY
```

The seven conditions, and what a failure means:

| Check | If it fails |
|---|---|
| Both policies present | 014 was not applied. Run `jobs.migrate` as `ramos_owner`. |
| Tenant `USING`/`WITH CHECK` strictly `tenant_id = ramos_tenant()` | An older or edited policy is in place. An `OR ramos_tenant() IS NULL` branch **is the defect** — every unscoped connection reads every tenant's keys. |
| Probe `polcmd` = `r` (SELECT) | `FOR ALL` would make the probed row writable and deletable from an unscoped connection. Measured: it does. |
| Probe roles exactly `{ramos_app}` | Empty means `TO PUBLIC`. `{ramos_owner}` means `ramos_app` did not exist when the migration ran — 014 refuses that, so seeing it means the policy was created by hand. |
| Probe has no `WITH CHECK` | A `WITH CHECK` on the probe could admit a written row. |
| RLS enabled **and** forced | Without FORCE the owner is exempt and both policies are inert. |
| `ramos_app` is `NOBYPASSRLS` | A `BYPASSRLS` runtime role ignores every tenant policy in the database. |
| Unscoped `count(*)` on `api_key` is `0` | This is the whole repair, stated as one number. Anything else means it did not take. |

### 11. Start

```bash
sudo systemctl enable --now ramos-secrets ramos cloudflared
curl -sS localhost:8000/api/health      # {"status":"ok"}
ss -ltnp | grep 8000                    # 127.0.0.1:8000 ONLY
```

If that last command shows `0.0.0.0:8000`, stop and fix it before going on.

Once the tunnel exists (§9), from a machine outside AWS:

```bash
curl -sSI https://ramos.yourfirm.com/login
curl -sS -H 'Host: not-your-domain.com' https://ramos.yourfirm.com/login   # expect 421
```

### 11b. BLOCKING MONITORING-ACCEPTANCE CHECK — run it once the app is up

**Monitoring that is wired but not delivering looks exactly like monitoring that
is fine.** Every defect this step exists to catch was live in production for the
whole life of the first deployment, and every one of them was invisible from the
template:

| What was wrong | What it looked like |
|---|---|
| The disk alarm's dimensions did not match the metric the agent publishes | A `ramos-disk-nearly-full` alarm permanently in ALARM, on a volume at 13.97% |
| The CloudWatch agent could not read either log file it was told to tail | A `/ramos/app` log group with **zero** streams |
| The SNS email subscription did not exist | Four alarms wired to a topic with nobody on it |

None of those fails a CloudFormation deploy. The stack reports CREATE_COMPLETE
for all three. **So this check is the acceptance gate, and a failure here means
the deployment is not finished.**

```bash
TOPIC=<AlarmTopicArn output>
INSTANCE=<InstanceId output>

# 1. The alarm topic has a CONFIRMED subscriber.
#    Confirmed, not merely present: an email subscription sits in
#    "PendingConfirmation" until somebody clicks the link, and an alarm wired to
#    an unconfirmed topic delivers nothing.
#
#    OBSERVED ON THIS DEPLOYMENT, and worth stating precisely because it is the
#    reason this is a check rather than a note: the template declares the
#    subscription, AlarmEmail was supplied at stack creation, the topic exists
#    and all four alarms reference it -- and the topic reported zero confirmed
#    AND zero pending subscriptions. The subscription was simply absent. WHICH
#    LIFECYCLE EVENT REMOVED OR PREVENTED IT HAS NOT BEEN ESTABLISHED; do not
#    assume a cause from this file.
#
#    What matters operationally is that a stack update is not the repair. With
#    the Subscription property unchanged, CloudFormation has nothing to act on.
#    Re-subscribing, and confirming, is what creates it.
aws sns get-topic-attributes --topic-arn "$TOPIC" \
  --query 'Attributes.[SubscriptionsConfirmed,SubscriptionsPending]' --output text
#    REQUIRE: first column >= 1. "0 1" means nobody has clicked yet; "0 0" means
#    there is no subscription at all and one must be created:
#    aws sns subscribe --topic-arn "$TOPIC" --protocol email --notification-endpoint <address>
#    then click the link in the mail and re-run this command until it reads >= 1.

# 2. The disk metric is published with the dimension set the alarm names.
aws cloudwatch list-metrics --namespace ramos --metric-name disk_used_percent \
  --query 'Metrics[].Dimensions' --output json
#    REQUIRE: one entry is exactly [{"Name":"InstanceId",...},{"Name":"path","Value":"/"}]
#    -- the rolled-up series the agent's aggregation_dimensions produces. If the
#    only entries also carry "device" and "fstype", the agent is running an older
#    config: re-run bootstrap.sh.

# 3. No alarm is sitting in ALARM at acceptance time.
aws cloudwatch describe-alarms --alarm-name-prefix ramos- --state-value ALARM \
  --query 'MetricAlarms[].[AlarmName,StateReason]' --output text
#    REQUIRE: empty. "No datapoints were received ... treated as [Breaching]"
#    here is the dimension-mismatch defect, not a real shortage.

# 4. The log group is actually receiving lines.
aws logs describe-log-streams --log-group-name /ramos/app \
  --query 'logStreams[].[logStreamName,lastIngestionTime]' --output text
#    REQUIRE: at least one stream, with a recent lastIngestionTime.
```

And on the instance, the same question the agent answers with silence:

```bash
sudo -u cwagent test -r /var/log/ramos/app.log && echo "agent can read its log source"
sudo tail -n 3 /opt/aws/amazon-cloudwatch-agent/logs/amazon-cloudwatch-agent.log
#    "permission denied" here means the log path is broken however healthy the
#    agent's systemd unit looks.
```

**If any of the four requirements is unmet, do not treat the deployment as
complete.** The application will serve correctly and nobody will be told when it
stops.

#### Applying a monitoring change to an instance that is already running

**Do NOT re-run `bootstrap.sh` on a provisioned production instance.** It is
idempotent, and that is not the point: it installs units, rewrites `.env`
handling, reinstalls packages and restarts services across the whole host, and a
monitoring change earns none of that. A live host gets the smallest delta that
carries the change, and nothing else.

There are therefore two paths, and they are not interchangeable:

| | Path |
|---|---|
| **Fresh or replacement instance** | `bootstrap.sh` does the whole provisioning, monitoring included. Nothing extra to do. |
| **Existing production instance** | The four files below, and a reload of the two services that read them. |

The delta is exactly what the monitoring repair added — nothing from the rest of
`bootstrap.sh` applies:

```bash
sudo -i
REPO=/opt/ramos          # the extracted artifact, already updated

# 0. ROLLBACK POINT FIRST. Without this copy there is nothing to go back to.
cp -a /opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json \
      /root/amazon-cloudwatch-agent.json.bak

# 1. The directory the agent is given read access through.
install -d -o syslog -g cwagent -m 0750 /var/log/ramos

# 2 + 3. The rsyslog rule and its rotation. Copy them out of the updated
#        bootstrap.sh rather than retyping: it is the only source for both.
#        The heredocs are marked RSYSLOG and LOGROTATE.
sed -n "/^cat > \/etc\/rsyslog.d\/49-ramos.conf <<'RSYSLOG'$/,/^RSYSLOG$/p" \
    "$REPO/deploy/aws/bootstrap.sh" | sed '1d;$d' > /etc/rsyslog.d/49-ramos.conf
sed -n "/^cat > \/etc\/logrotate.d\/ramos <<'LOGROTATE'$/,/^LOGROTATE$/p" \
    "$REPO/deploy/aws/bootstrap.sh" | sed '1d;$d' > /etc/logrotate.d/ramos
chmod 0644 /etc/rsyslog.d/49-ramos.conf /etc/logrotate.d/ramos

rsyslogd -N1                       # MUST pass before restarting anything
systemctl restart rsyslog
logrotate --debug /etc/logrotate.d/ramos   # parse check; --debug changes nothing

# 4. The agent's configuration. fetch-config restarts the agent itself.
install -m 0644 "$REPO/deploy/aws/cloudwatch-agent.json" \
    /opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json
/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
    -a fetch-config -m ec2 -s \
    -c file:/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json

# 5. The same proof bootstrap.sh makes, asked as the user that has to answer it.
logger -t ramos "monitoring rollout: verifying the rsyslog -> agent log path"
sleep 3
sudo -u cwagent test -x /var/log/ramos       && echo "dir  OK"
sudo -u cwagent test -r /var/log/ramos/app.log && echo "file OK"
tail -n 3 /opt/aws/amazon-cloudwatch-agent/logs/amazon-cloudwatch-agent.log
```

Then run checks 1–4 of step 11b above. The disk alarm needs two 300-second
periods of real data before it leaves ALARM; do not judge it sooner.

**`ramos.service` is NOT restarted, and does not need to be.** Nothing in this
repair touches the unit — the application still writes to the journal exactly as
before. rsyslog reads *from* the journal, so changing where rsyslog files those
lines is invisible to the producer, and rsyslog resumes from its journal cursor
after a restart. The only services that stop and start are `rsyslog` and
`amazon-cloudwatch-agent`. Restarting Ramos would drop in-flight requests to buy
nothing.

**Rollback**, if the change makes something worse:

```bash
rm -f /etc/rsyslog.d/49-ramos.conf /etc/logrotate.d/ramos
systemctl restart rsyslog
cp -a /root/amazon-cloudwatch-agent.json.bak \
      /opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json
/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
    -a fetch-config -m ec2 -s \
    -c file:/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json
# /var/log/ramos can stay; it is an empty 0750 directory owned by syslog:cwagent
# and nothing else refers to it.
```

**Know what rolling back returns you to**, because it is not a safe default: the
previous state is the one where `/ramos/app` receives nothing and the disk alarm
sits permanently in ALARM. Roll back only if this change has broken something
that was working — rsyslog failing to start, the agent refusing the config —
not because monitoring is still imperfect afterwards. Ramos itself is unaffected
either way.

### 11a. Reaching the application before the tunnel — and afterwards

**SSM Session Manager port forwarding.** This is NOT a workaround for the wait
that no longer exists. Cloudflare is approved, and this step keeps its place for
two reasons that outlive the approval:

- **The tunnel is §9 and this is §11a, deliberately.** At this point in the
  runbook the application has just started and no tunnel exists yet. Verifying
  it here is what stops §9 pointing a public hostname at something nobody has
  checked.
- **It stays the administrative path afterwards.** uvicorn binds `127.0.0.1` and
  the security group has no inbound rule, both permanently, so this remains the
  only way to reach the application from a workstation without going through
  Cloudflare — which is exactly what you want when you are diagnosing
  Cloudflare.

Port forwarding reaches it without changing any of that:

```bash
aws ssm start-session \
  --target <InstanceId> \
  --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["8000"],"localPortNumber":["8000"]}'
```

Then `http://127.0.0.1:8000/login` in a browser on your own machine.

It needs the Session Manager plugin installed locally
(`session-manager-plugin`), and the instance profile from §1b — the same
`AmazonSSMManagedInstanceCore` that step 3 already depends on. **It changes
nothing about the deployment**: no security-group rule, no public listener, no
NAT gateway, no route. The connection is an outbound WebSocket the SSM agent
already holds open, and every session is logged by Systems Manager, which is
strictly more accountability than an inbound rule would give.

> #### Do not open a temporary inbound rule instead. Here it is not merely
> untidy — it silently disables a security control.
>
> `production.env.example` sets `RAMOS_CLIENT_IP_HEADER=cf-connecting-ip`. That
> is safe for exactly one reason: Cloudflare's edge **overwrites** that header,
> and nothing can reach uvicorn except through the tunnel, so the value cannot
> be caller-supplied.
>
> Open an inbound rule — for a demo, for five minutes, for anyone — and the
> header arrives from whoever is calling. Ramos then believes it. The
> per-source login throttle counts attempts per client address, so an attacker
> who changes that header on every request is never the same source twice and
> **the throttle stops existing**. Nothing logs a fault, no page looks
> different, and the control is gone for as long as the rule is.
>
> Do not "fix" that by changing `RAMOS_CLIENT_IP_HEADER` either. Its correct
> value is a fact about the network in front of the process, and the network in
> front of the process is what the temporary rule changed. Use port forwarding,
> which changes neither.

### 12. Backups — the secondary, portable one

**RDS automated backups and point-in-time recovery are already on from step 2,
and they are the primary mechanism.** `BackupRetentionPeriod` is 14 days by
default, minimum 7 — the template will not deploy with backups off. They operate
below the SQL layer, so `FORCE ROW LEVEL SECURITY` cannot affect them and no
`BYPASSRLS` role is needed for them at all. **Nothing in this section is
required to have a backed-up deployment**, and if every step below is skipped
the database is still recoverable to any second in the retention window.

What this section adds is the one thing a snapshot cannot give: **a file
restorable anywhere** — a laptop, another account, another cloud, Postgres on
bare metal. An RDS snapshot can only ever become another RDS instance in the
same account.

#### What this deployment now has

| | |
|---|---|
| Bucket | `ramos-backups-<ACCOUNT_ID>-us-east-2`, created by the stack. Read it from the `BackupBucketName` output. |
| Encryption | SSE-KMS with the stack's own CMK, bucket keys on. A bucket policy **denies** any PutObject naming a different key. |
| Public access | All four Block Public Access settings on. |
| Versioning | Enabled — a delete writes a marker over a version that is still there. |
| Lifecycle | `postgres/` **hidden at 90 days, destroyed at 120** — see below. Incomplete multipart uploads aborted at 7. |
| Transport | Bucket policy denies anything that is not TLS. |
| Instance may | `s3:PutObject` and `s3:AbortMultipartUpload` under `postgres/*` (the second discards a *failed* upload's parts and cannot touch a completed object), `s3:ListBucket` scoped to that prefix, `kms:GenerateDataKey` + `kms:Decrypt` via S3 only. |
| Instance may **not** | `s3:GetObject`. `s3:DeleteObject`. Anything on any other bucket. |

**This is not the transit bucket of §4b and must never be.** That one is created
by hand as `ramos-transit-<epoch>`, is granted a temporary read for the length
of one file transfer, and is **deleted** in §4d. Writing backups there would put
every tenant's rows in a bucket whose entire design is that it is thrown away.

##### What "90 days" actually means on a versioned bucket

**A backup is hidden at 90 days and destroyed at 120.** Stated plainly because
the number alone does not say so, and the difference is thirty days of retained
client financial data:

| Day | What happens |
|---|---|
| 0 | Written. It is the current version, and the only one. |
| 90 | `ExpirationInDays` fires. On a versioned bucket this **deletes nothing** — S3 writes a delete marker and the object becomes *noncurrent*. It leaves `aws s3 ls` and is still stored, and still billed. |
| 120 | `NoncurrentVersionExpirationInDays` (30, counted from the day it became noncurrent) **permanently deletes the data**. |
| 120+ | The `RemoveExpiredDeleteMarkers` rule tidies the marker away. |

That is deliberate, not a miscalculation. The two numbers answer different
questions and no pair makes both exactly 90: **90 is the retention policy** —
how far back a restore can reach — and **30 is the recovery window for a backup
somebody deletes by accident**, which is the entire reason versioning is on.
Shortening the second to make the arithmetic tidy would spend real protection to
fix a label.

To see a "deleted" backup that is still recoverable, list versions rather than
objects — `aws s3api list-object-versions` shows the noncurrent copies and the
delete markers that `aws s3 ls` hides.

---

#### 12a. THE OPERATOR-ONLY STEP: the backup credential

**This cannot be automated from source and the reason is structural.** Read it
before deciding it is bureaucracy.

The other three secrets reach the instance through SSM Parameter Store, fetched
by `fetch-secrets.sh`. **That mechanism cannot be used here.** There is one
instance role, shared by every OS user on the host, and its grant is on
`parameter/ramos/production/*` — so any parameter under that prefix is readable
by the `ramos` user with a single `aws ssm get-parameter` call over IMDS. IAM
cannot distinguish OS users. Putting `RAMOS_BACKUP_URL` in Parameter Store would
hand the internet-facing process a `BYPASSRLS` credential that reads every
tenant's rows unscoped, which is exactly the boundary the `ramosbackup` account
exists to draw.

So the credential lives in one file, written once, by a person.

> **Four rules for every command below, and each one has a way of being broken
> by a perfectly reasonable-looking shortcut:**
>
> 1. **The password never becomes a command-line argument.** Anything in `argv`
>    is visible to every user on the box through `ps`, for as long as the
>    command runs. That rules out `psql -c "ALTER ROLE ... PASSWORD '...'"`.
> 2. **The password never reaches a history file.** `bash` records a here-doc's
>    *body* along with the command, and `psql` records every statement in
>    `~/.psql_history`. That rules out pasting it into either.
> 3. **It is a new secret.** Not the RDS master password, not `ramos_app`'s,
>    not `ramos_owner`'s. `ramos_backup` is `BYPASSRLS`; sharing its password
>    with a role that is not would silently upgrade that role's blast radius.
> 4. **Nothing here reads `/run/ramos/env`.** That file is the application's
>    and is owned by `ramos`. No step below sources it, prints it, or needs it.

##### Generate it — on your workstation, not on the instance

```bash
# HEX, not base64, and that is not a style preference. This value goes into a
# postgresql:// URI, where `/` `+` `=` `@` `?` `#` and `:` in the password half
# all have to be percent-encoded or the DSN parses wrongly -- and `openssl rand
# -base64` emits `/` and `+` freely. A hex password needs no encoding at all
# and cannot produce a DSN that silently connects as something else.
openssl rand -hex 24
```

Keep it in your password manager. It is written down in exactly two places: the
manager, and `/etc/ramos/backup.env` on the instance.

##### Path A — a FRESH environment, where the role does not exist yet

```bash
# Connect WITHOUT the password in the URI: omit it and libpq prompts, with echo
# off. A master password pasted into a connection string is rule 2 broken
# before you have even started.
psql "postgresql://ramos_master@<rds-endpoint>:5432/ramos?sslmode=verify-full&sslrootcert=/etc/ramos/rds-ca.pem"
```

```sql
-- Create it with NO password, then set the password with \password below.
-- `CREATE ROLE ... PASSWORD '...'` typed here lands in ~/.psql_history in
-- cleartext and, depending on log_statement, in the RDS log as well.
CREATE ROLE ramos_backup LOGIN BYPASSRLS;
GRANT CONNECT ON DATABASE ramos TO ramos_backup;
GRANT USAGE ON SCHEMA public TO ramos_backup;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO ramos_backup;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO ramos_backup;
\password ramos_backup
```

##### Path B — THIS PRODUCTION DEPLOYMENT, where the role already exists

`ramos_backup` was created in §5 as
`LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS`. **Do not re-create it and
do not re-run the `GRANT`s** — it is already correct. The only thing missing is
a password you know.

```bash
psql "postgresql://ramos_master@<rds-endpoint>:5432/ramos?sslmode=verify-full&sslrootcert=/etc/ramos/rds-ca.pem"
```

```sql
-- Confirm the role is what this expects before changing anything about it.
SELECT rolname, rolcanlogin, rolbypassrls, rolsuper, rolcreatedb, rolcreaterole
  FROM pg_roles WHERE rolname = 'ramos_backup';
-- expect: ramos_backup | t | t | f | f | f

\password ramos_backup
```

**`\password` is the whole point of both paths.** It prompts twice with echo
off, hashes the password *client-side*, and sends `ALTER ROLE ... PASSWORD
'SCRAM-SHA-256$...'` — so the cleartext never enters `~/.psql_history`, never
enters the server log, and never appears in `ps`. Typing the `ALTER ROLE`
yourself defeats all three at once.

**Setting a password on an existing role does not disturb anything else about
it**: not `BYPASSRLS`, not its grants, not the tables it can read. It also does
not affect `ramos_app`, `ramos_owner` or the master user.

##### Write the file

```bash
# On the instance, over SSM.

sudo install -m 0600 -o ramosbackup -g ramosbackup /dev/null /etc/ramos/backup.env

# The bucket name is not secret, so it goes in plainly. Read it from the stack
# output rather than retyping the account id.
BUCKET=$(aws cloudformation describe-stacks --stack-name ramos-production \
  --query "Stacks[0].Outputs[?OutputKey=='BackupBucketName'].OutputValue" --output text)
printf 'RAMOS_BACKUP_BUCKET=%s\n' "$BUCKET" | sudo tee /etc/ramos/backup.env >/dev/null

# The CMK, from the same stack outputs. REQUIRED: `aws s3 cp --sse aws:kms`
# without a key id resolves to the AWS-managed `aws/s3` key, and the bucket
# policy's DenyWrongEncryptionKey refuses it -- the first production backup
# failed exactly there, on CreateMultipartUpload, with an explicit deny in a
# resource-based policy. Naming the key adds no permission: it is the same key
# the instance role's kms:GenerateDataKey/kms:Decrypt grant already covers.
KMS_KEY=$(aws cloudformation describe-stacks --stack-name ramos-production \
  --query "Stacks[0].Outputs[?OutputKey=='KmsKeyArn'].OutputValue" --output text)
printf 'RAMOS_BACKUP_KMS_KEY_ID=%s\n' "$KMS_KEY" | sudo tee -a /etc/ramos/backup.env >/dev/null

# The DSN is secret. `read -rs` echoes nothing, and the value never becomes an
# argv: `printf` is a shell BUILTIN, so no process is created for `ps` to show.
# The `read` line itself is what lands in history -- not what you typed into it.
ENDPOINT=<rds-endpoint>
read -rsp 'ramos_backup password: ' PW && echo
printf 'RAMOS_BACKUP_URL=postgresql://ramos_backup:%s@%s:5432/ramos?sslmode=verify-full&sslrootcert=/etc/ramos/rds-ca.pem\n' \
  "$PW" "$ENDPOINT" | sudo tee -a /etc/ramos/backup.env >/dev/null
unset PW

# And clear the current shell's history for good measure -- the password was
# never in it, but the endpoint and the bucket were.
history -c
```

`sslmode=verify-full` with the CA `bootstrap.sh` installed, exactly as
`DATABASE_URL` uses. `rds.force_ssl` on the parameter group refuses a plaintext
connection at the server; `verify-full` is the half that checks the certificate.
Both are needed — either alone is bypassable by the other end.

**Prove the boundary, every time this file is touched:**

```bash
sudo -u ramos cat /etc/ramos/backup.env        # MUST be: Permission denied
sudo -u ramos ls /var/lib/ramos-backups        # MUST be: Permission denied
stat -c '%a %U %G' /etc/ramos/backup.env       # MUST be: 600 ramosbackup ramosbackup
```

**Rotation is Path B again**, in full: `\password ramos_backup` as
`ramos_master`, then rewrite the file with the same `read -rs` flow. Nothing
caches it — `ramos-backup.service` reads the file at each start, so the next
run picks it up with no restart of anything.

---

#### 12b. NEW or REPLACEMENT EC2 — nothing extra to do

`bootstrap.sh` step 8 installs `ramos-backup.service` and `ramos-backup.timer`
alongside the other three units, on a first provisioning. It **installs and does
not enable them**, like everything else in that step, and it does not create
`/etc/ramos/backup.env`.

So on a fresh host: run `bootstrap.sh` as normal, then do **12a** and **12d**.
There is no separate deployment of the units.

---

#### 12c. EXISTING PRODUCTION EC2 — targeted install, and DO NOT rerun bootstrap

> **`bootstrap.sh` IS NOT A MAINTENANCE TOOL AND MUST NOT BE REPLAYED ON THE
> RUNNING PRODUCTION INSTANCE.** It is first-provisioning for a fresh or
> replacement host. The header of that file says so and it is not a formality:
> a replay re-downloads packages, rebuilds the virtual environment, re-seeds
> `/etc/ramos/production.env` and restarts rsyslog under a live application.
> The two files this change adds are the *only* thing that needs to reach an
> existing host, and copying two units is not a reason to re-run provisioning.

The instance holds no git remote and pulls nothing, so the units arrive the same
way the application does — inside the artifact, from §4. Once `/opt/ramos` is at
a commit that contains them:

```bash
# On the instance, over SSM.

# 0. ROLLBACK POINT FIRST. There is nothing to go back to without it.
ls /etc/systemd/system/ramos-backup.*          # expect: no such file (first time)

# 1. Confirm the artifact actually carried them. If this fails, /opt/ramos
#    predates the change and the answer is a new transfer, NOT bootstrap.sh.
test -f /opt/ramos/deploy/aws/ramos-backup.service || echo "ARTIFACT TOO OLD"
test -f /opt/ramos/deploy/aws/ramos-backup.timer   || echo "ARTIFACT TOO OLD"

# 2. The two units. This is the whole of the rollout.
sudo install -m 0644 /opt/ramos/deploy/aws/ramos-backup.service /etc/systemd/system/
sudo install -m 0644 /opt/ramos/deploy/aws/ramos-backup.timer   /etc/systemd/system/
sudo systemctl daemon-reload

# 3. The account and the directory bootstrap.sh would have made. Already
#    present on this instance -- verify rather than assume, and create only
#    what is missing.
id ramosbackup
stat -c '%a %U %G' /var/lib/ramos-backups      # expect: 700 ramosbackup ramosbackup

# 4. THE CLOUDFORMATION HALF -- from CloudShell, NOT the instance.
#    Re-run the deploy command of step 2 UNCHANGED. It is written out in
#    exactly one place in this file, on purpose: a second copy is how the two
#    come to pass different parameters. Do not retype it from memory here.
```

Then read the bucket name the stack created, from CloudShell:

```bash
aws cloudformation describe-stacks --stack-name ramos-production \
  --query "Stacks[0].Outputs[?OutputKey=='BackupBucketName'].OutputValue" \
  --output text
```

**Nothing here touches `ramos.service`, `ramos-secrets.service`,
`cloudflared.service`, the virtual environment, `production.env`, rsyslog, the
CloudWatch agent or the application.** If a step above asks you to, stop: it is
the wrong procedure.

**The stack update in step 4 is the half people forget**, and skipping it gives
a nightly job that fails on its first upload with `AccessDenied` — the bucket
and the IAM grant are one change and go together.

---

#### 12d. Enable the timer, and fire one run by hand

```bash
# The TIMER, never the service. ramos-backup.service has no [Install] section
# precisely so that enabling it fails rather than attaching a full database
# dump to every boot.
sudo systemctl enable --now ramos-backup.timer

# `;` not `&&` -- if the start fails, the log tail is the one thing you need,
# and && would skip it.
sudo systemctl start ramos-backup.service ; sudo journalctl -u ramos-backup -n 60 --no-pager
```

**A timer nobody has fired is a hypothesis.** The hand-run above is what turns
it into a fact, and it is the only way to find a wrong password, a missing
`postgresql-client-17`, a bucket name typo or a KMS refusal before 06:15.

Expect, in the journal: a witness line naming a `FORCE`-RLS table and its live
row count, `dumped N bytes`, `verified: N/N rows of <table> are in the archive`,
`uploading s3://...`, `confirmed N bytes in S3`, `done`.

---

#### 12e. Inspecting it afterwards

```bash
# When it next runs, and when it last did.
systemctl list-timers ramos-backup.timer --all
systemctl status ramos-backup.timer

# The last run's outcome. A oneshot shows inactive (dead) when it SUCCEEDED;
# `failed` is the word to look for, not `inactive`.
systemctl status ramos-backup.service
journalctl -u ramos-backup --since '-2 days' --no-pager

# The local copies. backup-logical.sh keeps a week.
sudo ls -lh /var/lib/ramos-backups/

# The remote object. From CloudShell or a workstation -- NOT from the
# instance, which has no s3:ListBucket outside postgres/ and no GetObject.
aws s3 ls "s3://ramos-backups-<ACCOUNT_ID>-us-east-2/postgres/$(date -u +%Y/%m)/"
```

**Validate a local archive without restoring it:**

```bash
# Readable at all, and what is in it.
sudo -u ramosbackup pg_restore --list /var/lib/ramos-backups/ramos-<stamp>.dump | head

# ROWS, for a table RLS governs. THIS is the check; the table-of-contents
# above is not. pg_dump writes a TABLE DATA entry for an EMPTY table, so an
# archive blanked by --enable-row-security lists all 50 tables and holds
# nothing. Substitute the witness table the run's own journal line named.
sudo -u ramosbackup pg_restore --data-only --table=<witness> -f - \
     /var/lib/ramos-backups/ramos-<stamp>.dump | grep -c '^'
```

**Validate the remote object:** compare its size against the local file. That
is what the script itself does, with `list-objects-v2` and never `head-object` —
HeadObject has no IAM action of its own and is authorised by `s3:GetObject`.

```bash
aws s3api list-objects-v2 --bucket ramos-backups-<ACCOUNT_ID>-us-east-2 \
    --prefix postgres/ --query 'reverse(sort_by(Contents,&LastModified))[:5].[Key,Size,LastModified]' \
    --output table
```

---

#### 12f. When a backup fails

The unit is `Type=oneshot` and the timer will try again the next night, so a
single failure is not an outage. **A second consecutive failure is.**

```bash
journalctl -u ramos-backup -n 100 --no-pager
```

| What the journal says | What it means |
|---|---|
| `/etc/ramos/backup.env is 644 root root, expected 600 ramosbackup ramosbackup` | The `ExecStartPre` guard. Somebody edited the file as root. Fix the mode and owner — do **not** relax the guard. |
| `Failed to load environment files` / unit refuses to start | `/etc/ramos/backup.env` does not exist. §12a. |
| `RAMOS_BACKUP_URL is not set` | The file exists and is empty or misspells the name. |
| `pg_dump was refused by row-level security` | The URL names `ramos_app` or `ramos_owner`. **Do not add `--enable-row-security`** — see below. |
| `pg_dump is v16 and the server is v17` | `postgresql-client-17` was downgraded by an unrelated `apt` operation. Reinstall it from PGDG. |
| `the dump contains 0 rows of <table>` | The archive is RLS-blanked. The local dump is kept. This is the failure the whole design exists to catch. |
| `AccessDenied` on the upload | The stack update of §12c step 4 was not applied, or `RAMOS_BACKUP_PREFIX` was changed without changing the IAM resource. |
| `uploaded object is N bytes but the local dump is M` | A partial multipart upload. Re-run by hand; if it repeats, check the KMS grant. |
| Nothing at all at 06:15 | `RandomizedDelaySec=900` — it starts between 06:15 and 06:30. Check `systemctl list-timers` before concluding anything. |

**`pg_dump --enable-row-security` is NEVER the answer, and it is the one thing
in this section that can destroy a backup while reporting success.** It does not
grant access. It dumps only the rows the connecting role can currently *see* —
and with no tenant scope set, that is none of them — and it **exits zero**. You
get an archive of the right shape, with the right table of contents, containing
no client data, and you find out at restore time. `FORCE ROW LEVEL SECURITY`
binds the table's owner too; the answer is the `BYPASSRLS` role, never the flag.

**Rollback**, if the units themselves are the problem:

```bash
sudo systemctl disable --now ramos-backup.timer
sudo rm -f /etc/systemd/system/ramos-backup.service /etc/systemd/system/ramos-backup.timer
sudo systemctl daemon-reload
# /etc/ramos/backup.env and /var/lib/ramos-backups can stay -- neither is read
# by anything else, and deleting the directory deletes the local dumps.
```

The application is untouched by all of it: nothing in `ramos.service` names this
unit, and nothing here names `ramos.service`.

**Rolling the CloudFormation half back** is a separate and much larger decision.
The bucket is `DeletionPolicy: Retain`, so removing it from the template leaves
it in the account holding every backup taken so far — which is the intended
behaviour and not a leak to clean up in a hurry. If a stack update ever rolls
back and the retry then fails with *"bucket already exists"*, the recovery is to
confirm the bucket is **empty** and `aws s3api delete-bucket` it, or to import
it into the stack. Never delete a bucket with objects in it to unblock a deploy.

### 13. Prove a restore — the quarterly drill

**Quarterly, and once before you trust any of this.** Ninety days is the bucket
lifecycle too, so a quarterly cadence means every archive is covered by at least
one drill while it still exists. **Do not say "backups work" until a restore has
produced matching row counts and the policies came back with them.**

`backup-logical.sh` prints this procedure at the end of every run, with the
witness table and bucket key of that run filled in. What follows is the same
thing with the reasoning.

#### The four rules

1. **Restore into an isolated database that you name explicitly. Never into
   `ramos`.** `pg_restore --clean` would drop every object in whatever database
   it is pointed at, and the `-d` argument is one word away from production.
2. **`--exit-on-error`, always.** Without it `pg_restore` reports every error
   and still exits **zero**, so a restore that half-worked reads as a success.
3. **Verify rows for a table row-level security actually governs** — and the
   policies alongside them.
4. **Destroy the file afterwards.** It is every tenant's complete financial
   data, RLS-bypassed and decrypted, in one flat file.

#### The drill

```bash
# Prefer running this ON the application instance: it is hardened, it has no
# other users, and /var/lib/ramos-backups is already 0700 ramosbackup. A laptop
# is the realistic alternative and is exactly where a forgotten dump survives.
sudo -u ramosbackup -H bash

DRILL="ramos_drill_$(date -u +%Y%m%d)"
[ "$DRILL" != ramos ] || { echo "refusing"; exit 1; }
DUMP=/var/lib/ramos-backups/drill.dump

# 1. The archive. Re-use last night's local copy if it is still there; pulling
#    from S3 needs s3:GetObject, which the INSTANCE ROLE deliberately does not
#    have -- so an S3 pull is done from CloudShell with your own credentials
#    and the file moved in, or simply drill the local copy.
ls -lh /var/lib/ramos-backups/

# 2. An isolated database on the same RDS instance. Isolated at the database
#    level: a separate instance would be better still and costs a restore of a
#    snapshot, which is a bigger drill than this one.
createdb -h <rds-endpoint> -U ramos_master "$DRILL"

# 3. Restore. --exit-on-error is rule 2.
pg_restore --dbname="postgresql://ramos_master:...@<rds>/$DRILL" \
           --no-owner --no-privileges --exit-on-error "$DUMP"

# 4. ROWS, for a table RLS governs. Use the witness table named in that run's
#    own journal line -- NOT price_bar, which is shared market-reference data
#    and is not under FORCE RLS, so an RLS-blanked dump would carry every one
#    of its rows and the drill would pass on an archive with no client data.
psql "postgresql://ramos_master:...@<rds>/$DRILL" -c \
     'SELECT count(*) FROM <witness>'

# 5. AND THE POLICIES. Row counts say the data arrived; they say nothing about
#    whether tenant isolation did. A restore that loses pg_policy rows is a
#    database that serves every tenant's data to every tenant, and it looks
#    completely healthy. Compare BOTH numbers against live.
psql "postgresql://ramos_master:...@<rds>/$DRILL" -tAc \
     'SELECT count(*) FROM pg_policy'
psql "postgresql://ramos_master:...@<rds>/$DRILL" -tAc \
     'SELECT count(*) FROM pg_class WHERE relforcerowsecurity'
```

#### Cleanup — only after 4 and 5 both passed

```bash
# Drop ONLY the database named above. Type the variable, never a literal.
dropdb -h <rds-endpoint> -U ramos_master "$DRILL"

# And destroy the archive. shred, not rm.
shred -u "$DUMP"

# Confirm both.
psql "postgresql://ramos_master:...@<rds>/postgres" -tAc \
     "SELECT datname FROM pg_database WHERE datname LIKE 'ramos_drill%'"   # expect empty
ls /var/lib/ramos-backups/drill.dump 2>/dev/null && echo "STILL THERE"
```

#### Three things the drill must not do

- **Never run the Ramos migration runner against a restored database.** It is
  not a repair tool. It would apply whatever migrations the checked-out source
  happens to have to a snapshot of production, and a drill that ends by
  *mutating* the thing it was verifying has verified nothing.
- **Never use `REASSIGN OWNED`.** The dump is `--no-owner`, so there is nothing
  to reassign; running it moves every object owned by the named role in one
  irreversible statement, and on the wrong connection that role is production's.
- **Never pass `--enable-row-security` to anything**, at any point, for any
  reason. See §12f.

**A failed drill is a real finding, not a chore that went wrong.** Row counts
short of live, a missing `pg_policy` count, or a non-zero `pg_restore` exit all
mean the archives taken since the last good drill are suspect. RDS PITR is
unaffected and remains the primary recovery path while it is investigated.

---

## Updating to the multi-factor release

**READ THIS BEFORE THE ORDINARY UPDATE BELOW.** This release makes TOTP
multi-factor authentication mandatory. It adds a database migration and a new
secret, and the application **refuses to start** without the secret -- which is
deliberate, because a deployment that cannot store a second factor cannot
complete a single sign-in, and failing at boot is better than failing on the
first advisor who tries to log in.

The order matters. Doing step 1 after step 4 gives a service that will not start.

### 1. Create the secret (ONE TIME, before anything is deployed)

`RAMOS_MFA_KEY` encrypts stored TOTP secrets with AES-256-GCM. It is base64 of
32 random bytes and it is **not** in the artifact, the repository or the
database.

```bash
# Workstation, from the repo:
venv/Scripts/python.exe -m ramos.jobs.bootstrap --mfa-key
# prints: RAMOS_MFA_KEY=<value>

# CloudShell -- paste the VALUE only:
aws ssm put-parameter \
  --name /ramos/production/RAMOS_MFA_KEY \
  --type SecureString \
  --key-id alias/ramos \
  --value '<value>' \
  --description 'AES-256 key for stored TOTP secrets'
```

**`--key-id alias/ramos` IS NOT OPTIONAL, and omitting it produces a deployment
that will not start.** The instance role's `kms:Decrypt` grant names exactly one
key -- this stack's CMK (`EncryptionKey`, aliased `alias/ramos`) -- and is
further restricted by `kms:ViaService = ssm`. A SecureString created under the
account default (`alias/aws/ssm`) is therefore **undecryptable by the
instance**: `fetch-secrets.sh` fails, `/run/ramos/env` is never written, and
`ramos.service` refuses to start for want of a key that exists and that it
cannot read. The three existing parameters are all created with this same flag.

**No IAM change is required.** `ssm:GetParameter` is already granted on
`arn:aws:ssm:<region>:<account>:parameter/ramos/production/*`, which covers this
name, and `kms:Decrypt` is already granted on the key this parameter will use.
**No KMS change is required**: the key already exists and its policy is
unchanged -- this adds a fourth parameter under it, not a fourth key.

Verify it exists, **and that it is under the right key**, without printing it:

```bash
# Name, type, AND the KMS key it was encrypted under -- the last is the one
# that silently breaks the deployment if it is wrong.
aws ssm describe-parameters \
  --parameter-filters 'Key=Name,Values=/ramos/production/RAMOS_MFA_KEY' \
  --query 'Parameters[0].{Name:Name,Type:Type,KeyId:KeyId}' --output table
# KeyId must be this stack's key, not alias/aws/ssm.
# and that it is the right length, still without revealing it:
aws ssm get-parameter --name /ramos/production/RAMOS_MFA_KEY --with-decryption \
  --query 'Parameter.Value' --output text | base64 -d | wc -c
# must print 32
```

**Rotating this key invalidates every enrolment.** The stored ciphertext is
versioned (`v1.`) so a future rotation can be migrated, but no migration tool
exists yet -- so changing the value today means every advisor enrols again. It
is deliberately **not** derived from `RAMOS_SESSION_SECRET`, so rotating that
one is unaffected.

### 2. Deploy the artifact

Follow *Updating* below as usual. Two steps in it are not optional for this
release:

* `pip install -r /opt/ramos/requirements-production.txt` -- three new packages
  (`PyOTP`, `segno`, `cryptography`). The venv is **updated in place**; it does
  not need recreating.
* the migration, which is step 4 here.

### 3. Reload the secrets BEFORE starting the application

The artifact ships a new `fetch-secrets.sh` that reads one more parameter. The
running `/run/ramos/env` predates it, so it must be regenerated or the
application starts without the key and refuses:

```bash
sudo systemctl restart ramos-secrets
# Confirm the variable is present WITHOUT printing its value:
sudo grep -c '^RAMOS_MFA_KEY=' /run/ramos/env   # must print 1
```

### 4. Apply migration 015

```bash
sudo -u ramos RAMOS_ENV=production \
  /opt/ramos/venv/bin/python -m ramos.jobs.migrate
```

Run as the role that owns the tables (see step 5 of the install). The migration
is `015_mfa_totp.sql`: it creates four tables and **alters, drops and rewrites
nothing**. There is no backfill -- "not enrolled" is the absence of a
`user_mfa` row, so every existing account is already in the correct state the
moment it runs. It is wrapped in `BEGIN`/`COMMIT` and every statement is
`CREATE ... IF NOT EXISTS`, so re-running it is running it once.

### 5. Start, then enrol YOURSELF first

```bash
sudo systemctl start ramos
```

Then, **before telling any advisor**, sign in at https://rcgplatform.com with
your administrator account. You will be sent straight to enrolment: scan the QR,
enter a code, and **save the recovery codes that are shown once**.

There is no bypass, no grace period and no role exemption -- an administrator is
enrolled exactly as an advisor is. If you abandon enrolment half-way nothing is
damaged: the secret stays pending, authenticates nobody, and the next sign-in
starts again.

**If you lock yourself out** -- lost the phone and the recovery codes -- another
administrator can reset your factor from Admin -> Users.

**If you are the SOLE administrator**, the last resort needs `--reset-mfa`:

```bash
aws ssm start-session --target <instance-id>
sudo -u ramos /opt/ramos/venv/bin/python -m ramos.jobs.bootstrap   --email you@example.com --reset-mfa
```

**`--reset-mfa` is not optional here, and that is worth stating.** Without it
the command sets a password and nothing else -- so you would sign in with the
new password and be challenged by the authenticator you no longer have. The
flag clears the factor, so the next sign-in is a fresh enrolment.

It is **not a bypass**: it hands out no session, the enrolment still has to be
completed before one exists, and reaching the command requires a shell on the
instance -- which in this deployment means an authenticated
`aws ssm start-session` against an IAM principal, a stronger proof than any web
form could ask for. It is deliberately opt-in so that an ordinary password reset
does not silently destroy somebody's working second factor.

### Rotating RAMOS_MFA_KEY

**Read this before changing that parameter.** Every stored TOTP secret is
encrypted under it, so replacing the value makes every existing enrolment
undecryptable.

**What happens if you simply replace it.** Nothing silent and nothing
destructive to the data, but every advisor is locked out of their second factor
until an administrator resets them:

* `secretbox.open_` raises on the old ciphertext (GCM authentication fails).
* `complete_mfa` catches that and **denies** -- it does not regenerate, does not
  fall back, and does not admit anybody. It logs `MFA secret could not be
  opened for user <id>` with no secret in the line.
* The advisor sees the ordinary generic refusal. Their row still says `active`,
  so they are *not* silently pushed into a fresh enrolment either -- which is
  deliberate: quietly re-enrolling somebody whose secret became unreadable would
  be indistinguishable, from the outside, from an attacker causing exactly that.
* The repair is per account: an administrator uses **Reset 2FA**, and the
  advisor enrols again under the new key.

So: replacing the key does not corrupt anything and does not let anybody in. It
costs every advisor a re-enrolment, and it needs an administrator who can still
sign in -- which, since their own factor is also unreadable, means the host-side
recovery below.

**What makes a real rotation possible later.** The stored value is a versioned
envelope:

    v1.<base64 nonce>.<base64 ciphertext||tag>

The version is the FIRST field, read before anything else is interpreted, and
`open_` refuses a version it does not know rather than guessing. A rotation
therefore ships `v2`, keeps the `v1` branch, and re-encrypts rows in the
background; a half-migrated table stays readable throughout. **That tooling does
not exist yet** and is not part of this release -- what exists is the property
that makes writing it a migration rather than a guess.

**If you must rotate:**

1. Decide it is worth a re-enrolment for every advisor. It usually is not --
   this key is not exposed to users, is not transmitted anywhere, and lives only
   in SSM and in `/run/ramos/env` on tmpfs.
2. Make sure at least one administrator can reach the host (SSM Session
   Manager), because the web path will be shut for everybody.
3. Put the new value in SSM, `systemctl restart ramos-secrets ramos`.
4. Recover the first administrator with `jobs.bootstrap` on the host, then use
   **Reset 2FA** on the admin screen for everybody else.

**It is deliberately not derived from `RAMOS_SESSION_SECRET`**, so rotating the
session secret -- an ordinary, responsible act -- has none of these
consequences.

### Rolling back

**The migration does not need to be rolled back and should not be.** The
previous release reads none of the four new tables, so leaving them in place
costs nothing. Dropping them would destroy live enrolments and force every
advisor to enrol again.

An application-only rollback is therefore safe: extract the previous artifact,
reinstall its requirements, restart. Sign-in returns to password-only, because
the old code has no second-factor step. The enrolments remain and are picked up
again if you roll forward.

---

## Updating

**There is no `git pull` here either, and for the same reason as step 4** --
`/opt/ramos` was extracted from a tarball, so it is not a git working tree and
there is no remote for it to pull from. An update is the same transfer as step
4, at a newer commit:

```bash
# 1. Workstation: build the new artifact exactly as in 4a, at the new commit.
# 2. CloudShell:  stage it and grant the temporary read, as in 4b.
# 3. Instance:
sudo -i
sudo systemctl stop ramos
cd /tmp && aws s3 cp "s3://<BUCKET>/<ARTIFACT>" . \
        && aws s3 cp "s3://<BUCKET>/<ARTIFACT>.sha256" .
sha256sum -c "<ARTIFACT>.sha256"        # STOP if this does not say OK
tar xzf "<ARTIFACT>" -C /opt            # extracts over the existing tree
sudo /opt/ramos/venv/bin/python -m pip install -r /opt/ramos/requirements-production.txt
sudo /opt/ramos/venv/bin/python -m pip install --no-deps -e /opt/ramos/services/analytics
# migrations as ramos_owner, per step 5
sudo systemctl start ramos
# 4. CloudShell: revoke and delete, as in 4d.
```

**`tar xzf` extracts over the old tree and does not delete anything the new
artifact no longer contains.** A file removed from the repository survives on
the instance until somebody removes it by hand. If that matters for a given
update -- a module deleted, a renamed unit file -- move the old tree aside
(`mv /opt/ramos /opt/ramos.old`) and extract clean, rather than trusting the
overlay.

**Re-running `bootstrap.sh` after an update is safe and is usually what you
want**, since it reinstalls the unit files from the new artifact. It does not
restart anything, so finish with the `systemctl` line above.

**Do not run the test suite here.** `tests/dbguard.py` refuses it — the target
is remote and `RAMOS_ENV=production`, either of which is disqualifying — but
the reason it refuses is worth knowing: the suite creates and force-deletes
tenants, portfolios and price history, and unsetting `DATABASE_URL` does not
help because `config.py` reads `.env` on the first `import ramos`. Test on a
workstation against a scratch database.
