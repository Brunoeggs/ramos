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

## Why it tails `/var/log/syslog` rather than reading the journal

The agent's log collector consumes FILES. Ubuntu 24.04 ships rsyslog with
journald forwarding enabled, so everything `ramos.service` and
`cloudflared.service` write to the journal is also a line in `/var/log/syslog`
carrying their `SyslogIdentifier` — `ramos` and `cloudflared`, set explicitly in
both units so the lines are greppable. Tailing a file that definitely exists
beats a journald integration whose availability varies with the agent version.

Check it after provisioning:

```bash
grep -c ' ramos\[' /var/log/syslog
```

If that is zero, rsyslog is not running and this ships nothing:

```bash
systemctl status rsyslog
```

`bootstrap.sh` makes the same check itself and refuses to finish if
`/var/log/syslog` is missing or empty, for the same reason.

## Why disk and memory

EC2 publishes CPU, network and EBS I/O for free. It does **not** publish disk
usage or memory, because those need an agent inside the guest — and disk usage
is the one that actually takes this deployment down: a full root volume stops
the journal, the workbook sync and every Postgres client write at once.

Reported at 300s to match the alarm periods in `infrastructure.yaml`. An alarm
evaluating faster than its data arrives flaps on missing data, and those alarms
treat missing data as breaching on purpose.

## The second log stream

`/var/log/amazon/ssm/amazon-ssm-agent.log` is every SSM Session Manager
session, as a record of who logged in and what they typed. This is the audit
trail that replaces "nobody else has the SSH key". The path is where the SSM
agent writes when session logging is enabled in the SSM document.
