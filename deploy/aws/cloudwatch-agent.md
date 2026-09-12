# Why `cloudwatch-agent.json` looks the way it does

This file exists because the reasoning below used to live *inside*
`cloudwatch-agent.json`, in arrays under a key named `"//"`.

That is a widespread convention for commenting JSON, and it is the reason the
first real provisioning run failed: the CloudWatch agent validates its
configuration against a schema, and `//` is not a key in that schema. The agent
refused the file. The emergency repair on the instance was to delete the
comment entries, after which it validated and the agent ran.

**Be precise about what went wrong, because the obvious lesson is the wrong
one.** `"//"` is perfectly legal *JSON* — it is an ordinary string key, and
`json.loads` accepts the old file without complaint. So "JSON has no comments"
is true but is not the defect, and a test that merely parsed the file would
have passed before the fix and after it, proving nothing. What the agent
rejected was an *unknown key*. The guard in `test_aws_deployment.py` is
therefore written as "no key named `//` anywhere in the document", not as
"the document parses".

The configuration itself was never wrong. Nothing about what is collected
changed when the comments were removed.

## Two jobs

Ship the logs, so `journalctl` is not the only copy of an incident; and publish
the handful of host metrics EC2 does not.

## Why it tails a file at all, and why that file is `/var/log/ramos/app.log`

The agent's log collector consumes FILES. It has no journald input, so the
journal that `ramos.service` writes to has to reach a file before any of it
reaches CloudWatch. Ubuntu 24.04 ships rsyslog with journald forwarding enabled,
so every line both units write already carries their `SyslogIdentifier` —
`ramos` and `cloudflared`, set explicitly in both units — into rsyslog.

**It used to tail `/var/log/syslog`, and that shipped nothing at all.** The log
group had zero streams for the entire life of the first deployment. The cause
was not rsyslog and not the agent's configuration in any way a schema could
check — it was file permissions:

| Source it was told to tail | Why `cwagent` could not read it |
|---|---|
| `/var/log/syslog` | `0640 syslog:adm`, and the agent's user is not in `adm` |
| `/var/log/amazon/ssm/amazon-ssm-agent.log` | The file is `0644`, but `/var/log/amazon` and `/var/log/amazon/ssm` are `0700 root:root`, so it cannot be reached |

The agent said so, in its own log, once per retry:
`Failed to tail file /var/log/syslog: permission denied`.

**Neither is fixed by widening permissions.** Putting `cwagent` in `adm` buys
one file at the price of granting a daemon read access to `auth.log` and every
other `adm` log on the host. `chmod`-ing `/var/log/amazon` fights the SSM
agent's own design and is undone by its next package update. Running the agent
as root to read a log file is not a trade worth discussing.

So `bootstrap.sh` installs an rsyslog drop-in — `/etc/rsyslog.d/49-ramos.conf` —
that writes the lines this deployment wants into one file whose **group is
`cwagent`**:

```
/var/log/ramos/           0750 syslog:cwagent
/var/log/ramos/app.log    0640 syslog:cwagent
```

The agent can read exactly that file and nothing else it was not given. The rule
carries no `stop`, so those lines still reach `/var/log/syslog` as before —
nothing about the host's own logging changes.

### What is in it

Three matches, one file:

- `programname == "ramos"` — the application: startup, health requests,
  rejected `Host` headers, refusals, tracebacks.
- `programname == "cloudflared"` — the ingress the application sits behind.
- `systemd` or `kernel` messages **whose text names one of this deployment's
  units** (`ramos.service`, `ramos-secrets.service`, `cloudflared.service`).

The third clause is for the one thing the first two cannot show: **why the
application stopped.** `ramos.service` runs under `MemoryMax=1500M`, and when
the kernel OOM-kills a worker the line comes from `kernel`, while systemd's
*"a process of this unit has been killed by the OOM killer"* comes from
`systemd`. Neither carries the `ramos` identifier, so without this the log group
would show the application going quiet and never say why.

Matching the unit name catches that rather than missing it: a `MemoryMax=`
breach is a **cgroup** OOM and the kernel's line names the victim's cgroup —
`oom_memcg=/system.slice/ramos.service`, `task_memcg=…` — so the unit name is in
the message text. A host-wide OOM names the victim's cgroup in `task_memcg` for
the same reason.

**It deliberately does not match on severity.** An earlier draft took every
message of severity err-or-higher from any facility. That would have swept
unrelated daemon failures — cron, apt, sshd — into a log group called
`/ramos/app`, which is the same "the name stopped describing the contents"
defect this file is otherwise fixing. Breadth is not the goal; explaining a
Ramos failure is. Unrelated host errors remain where they already are, in
`/var/log/syslog` and the journal on the instance.

### What is no longer collected, and why that is deliberate

`/var/log/amazon/ssm/amazon-ssm-agent.log` is gone from the config. Its parent
directories are `0700 root:root` **by the SSM agent's design**, and the record it
was there to provide — who opened a session and what they ran — is available
where it belongs: Session Manager's own logging, configured in the SSM document
to deliver to CloudWatch Logs or S3, plus CloudTrail for the `StartSession` API
calls. Collecting it from the filesystem was always the weaker copy of that, and
it was never actually collected.

The host's full `/var/log/syslog` is not shipped either. The severity clause
above carries the part of it that matters for this deployment without the
privilege grant that reading the whole file would need.

### Who owns the log group — and why this file does not declare retention

**CloudFormation owns the log group, its retention and its CMK. The agent only
writes to it.** `infrastructure.yaml` creates `AppLogGroup` with
`RetentionInDays: 30` and `KmsKeyId`, and the instance role deliberately does
**not** carry `logs:CreateLogGroup` — the comment beside that statement, and
§"IAM" of `README.md`, both already said so before this file did.

This config therefore declares **no `retention_in_days`**, and that absence is
the point rather than an oversight.

It used to. The value was the same 30, so nothing was ever wrong with the
number — what was wrong was the second owner. Declaring retention here makes the
agent try to *manage* the group rather than write to it, and the first
production rollout logged the consequence on a loop:

```
AccessDeniedException: not authorized to perform logs:DescribeLogGroups
```

Nothing broke: the stream was created, application log events and metrics
uploaded, the corrected disk rollups published. The agent simply asked a
question its role is not allowed to ask, forever, in its own log.

**The fix is to stop asking, not to widen IAM.** Adding `logs:DescribeLogGroups`
(and then, inevitably, `logs:PutRetentionPolicy`) would hand a runtime agent on
an internet-adjacent instance the ability to inspect and re-time every log group
under `/ramos/*` — to buy agreement on a number the stack already sets. If a
future change appears to need those permissions, the question to ask first is
why the agent is managing infrastructure it does not own.

Retention changes in `infrastructure.yaml`. Nowhere else.

### Rotation is part of the permission, not separate from it

`bootstrap.sh` also writes `/etc/logrotate.d/ramos`, and its `create 0640 syslog
cwagent` line is load-bearing. Without it, the first rotation recreates the file
from rsyslog's defaults as `0640 syslog:adm`, the agent loses access at midnight
on day one, and the only symptom is a log group that quietly stops updating.

### The check `bootstrap.sh` makes

The old check asked whether `/var/log/syslog` exists and is non-empty. It does
and it is — the check passed for the whole life of a deployment that was
shipping no logs, because it asked a weaker question than the one that decided
the outcome. It now writes one marker line and then reads the file back **as
`cwagent` itself**:

```bash
logger -t ramos "bootstrap: verifying the rsyslog -> CloudWatch agent log path"
sudo -u cwagent test -r /var/log/ramos/app.log
```

That is the question that matters, asked as the user that has to answer it.

## Why disk and memory

EC2 publishes CPU, network and EBS I/O for free. It does **not** publish disk
usage or memory, because those need an agent inside the guest — and disk usage
is the one that actually takes this deployment down: a full root volume stops
the journal, the workbook sync and every Postgres client write at once.

Reported at 300s to match the alarm periods in `infrastructure.yaml`. An alarm
evaluating faster than its data arrives flaps on missing data, and those alarms
treat missing data as breaching on purpose.

## The dimension contract with `infrastructure.yaml`

`AlarmDiskSpace` names exactly two dimensions, `InstanceId` and `path=/`. **A
CloudWatch alarm matches a dimension set exactly, never a subset**, so what this
file publishes and what that alarm names have to be the same set — and for the
first deployment they were not.

The disk plugin's natural dimensions are `path`, `device` **and** `fstype`, so
with `InstanceId` appended the real signature in production was
`{InstanceId, path=/, device=nvme0n1p1, fstype=ext4}`. The alarm matched none of
it. No datapoint ever arrived, `TreatMissingData: breaching` fired on the first
evaluation, and the alarm sat in ALARM from day one on a volume at 13.97% —
reported live as *"No datapoints were received for 2 periods and 2 missing
datapoints were treated as [Breaching]"*.

The fix is on this side, not the alarm's:

```json
"aggregation_dimensions": [["InstanceId"], ["InstanceId", "path"]],
"disk": { "drop_device": true, ... }
```

`aggregation_dimensions` publishes rolled-up series with exactly the listed
dimension sets, so `{InstanceId, path}` — the pair the alarm names — becomes a
series that really exists. `["InstanceId"]` is listed alongside it so the memory
metric, which has no `path`, keeps a roll-up of its own. `drop_device` keeps the
volatile device name out of the detailed series as well.

**Why this survives instance replacement**, which naming `device` and `fstype`
in the alarm would not have:

- `path` is a mount point — a property of the filesystem layout, not of the
  hardware. It is `/` on Nitro and on Xen, on x86-64 and on arm64.
- `device` is not. It is `nvme0n1p1` on this instance and `xvda1` on an older
  family, and it changes with the instance type rather than with anything the
  deployment decides.
- `fstype` follows the AMI.
- `InstanceId` is `!Ref AppInstance` in the template and `${aws:InstanceId}`
  here, so both sides re-resolve to the same new instance automatically.

The alarm still detects both things it is for: a genuinely full volume, because
the rolled-up series carries the real value; and an agent that has stopped
reporting, because `TreatMissingData: breaching` is unchanged and the series
then goes missing for real rather than having never existed.

Do not trust this document over the account. `README.md` step 11b runs
`aws cloudwatch list-metrics --namespace ramos` as a blocking acceptance check,
because the comment that used to describe this dimension set was wrong and
nothing noticed for a whole deployment.
