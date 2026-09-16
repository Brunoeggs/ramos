#!/usr/bin/env bash
#
# Provision a fresh Ubuntu 24.04 EC2 instance to run Ramos.
#
# Run over SSM Session Manager, not from user-data. User-data output goes to a
# console log nobody reads, and a script that fails halfway through it leaves an
# instance that looks up and is not. This is meant to be watched.
#
#     aws ssm start-session --target i-0123456789abcdef0
#     sudo -i
#     # /opt/ramos comes from the artifact built and transferred in README.md
#     # step 4 -- there is no git remote to clone from, and this script does
#     # not fetch anything itself; it only requires the tree to be there.
#     bash /opt/ramos/deploy/aws/bootstrap.sh
#
# It is idempotent: every step checks before acting, so a re-run after a fixed
# failure resumes rather than duplicating.
#
# ===========================================================================
# WHAT "IDEMPOTENT" DOES AND DOES NOT LICENCE
# ===========================================================================
#
# WHEN TO RUN THIS SCRIPT, and it is only these two:
#
#   1. FIRST PROVISIONING of a fresh or replacement instance.
#   2. RESUMING AN INTERRUPTED FIRST PROVISIONING, after the underlying
#      failure has been fixed. That is what the idempotency above is for.
#
# IT IS NOT A MAINTENANCE TOOL, and the sentence above is the reason this
# warning has to sit next to it. "Idempotent" is a statement about what a
# re-run does to a HALF-PROVISIONED host: it resumes instead of duplicating.
# It is NOT a statement that replaying the whole script on an already
# provisioned, accepted, traffic-serving production instance is a safe or
# ordinary thing to do. It reinstalls packages, rewrites unit files, reinstalls
# configuration and restarts services across the entire host -- a blast radius
# no routine change earns, and one that a reader of that one line alone would
# not expect.
#
# ON AN EXISTING PRODUCTION INSTANCE, DO NOT REPLAY THIS SCRIPT. Use the
# targeted maintenance and rollout procedure in deploy/aws/README.md instead --
# it exists precisely so that a change reaches a live host as the smallest
# delta that carries it, and it names, per change, which files to install and
# which services to reload.
#
# IF deploy/aws/README.md IS NOT ON THIS HOST, STOP. It is deliberately not
# shipped in the EC2 artifact -- it is an operator document, read on the
# workstation or in CloudShell, and its absence here is by design rather than a
# missing file. Obtain the canonical runbook from the repository and follow it;
# do not improvise a production change from this script because it is the only
# thing to hand.
#
# WHAT IT DOES NOT DO, on purpose:
#   - create the database roles          (needs the RDS master password)
#   - write the SSM parameters           (needs the secrets)
#   - create the Cloudflare tunnel       (needs your Cloudflare login)
#   - run migrations                     (needs ramos_owner's credential)
# Those are steps 5-9 of deploy/aws/README.md and each needs a human decision.

set -euo pipefail

REPO="${RAMOS_REPO:-/opt/ramos}"
DATA_DIR="${RAMOS_DATA_DIR:-/var/lib/ramos/data}"
PY="${RAMOS_PYTHON:-python3.12}"

step() { printf '\n\033[36m[%s]\033[0m %s\n' "$1" "$2"; }
ok()   { printf '      \033[32m%s\033[0m\n' "$*"; }
# A third level between ok() and die(). The Cloudflare token is legitimately
# absent on a fresh host -- an operator provisions it in step 9 -- so reporting
# that has to be louder than ok() and must not exit like die().
warn() { printf '      \033[33m%s\033[0m\n' "$*" >&2; }
die()  { printf '      \033[31m%s\033[0m\n' "$*" >&2; exit 1; }

#: The Cloudflare connector's bearer token. THIS SCRIPT NEVER WRITES IT -- see
#: step 3, where the directory is created, and step 7, where its state is read.
TUNNEL_TOKEN=/etc/cloudflared/tunnel-token

run() {
    # Run a command, DIE if it fails, and echo its first line of output.
    #
    # This exists because `ok "$(some --version)"` silently swallows failure:
    # the simple command `set -e` sees is `ok`, whose own exit status is
    # printf's zero, so the inner substitution's failure is discarded entirely.
    # There is not even a $? left for anyone to check by hand.
    #
    # That is not academic here. Every version line in this script sits
    # immediately after an idempotency gate of the form
    # `if ! command -v x; then install x; fi` -- and `command -v` only proves a
    # file exists and is executable, not that it RUNS. A partially-installed or
    # corrupted binary from an interrupted earlier run passes the gate, is
    # skipped, then fails to execute -- and its error text gets printed in
    # green as `ok`, on a script whose header says it is meant to be watched.
    local out
    out=$("$@" 2>&1) || die "$1 failed: $(printf '%s' "$out" | head -2)"
    printf '%s' "$out" | head -1
}

[ "$(id -u)" -eq 0 ] || die "run this as root (sudo -i)"
[ -d "$REPO" ] || die "$REPO does not exist -- clone the repository there first"

# ---------------------------------------------------------------- packages
step 1 "System packages"
export DEBIAN_FRONTEND=noninteractive

# NOTE, recorded rather than worked around: `apt-get update` exits 0 as long as
# ANY index refreshed, printing only a `W:` for the rest. `set -e` therefore
# gives no protection against a stale or unreachable mirror here; the install
# below is what actually fails, and it fails loudly.
apt-get update -qq

# PostgreSQL client SEVENTEEN, from PGDG.
#
# Ubuntu 24.04 shipped before PostgreSQL 17 and its own repositories stop at
# postgresql-client-16. `pg_dump` REFUSES a server whose major version is newer
# than its own -- it is a hard error, not a warning -- and the RDS instance this
# template creates is 17. With the distribution package, every nightly run of
# backup-logical.sh would fail at its first command, forever, until somebody
# noticed the one thing nobody looks at until they need it.
install -d -m 0755 /usr/share/postgresql-common/pgdg
curl -fsS --max-time 30 -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
    https://www.postgresql.org/media/keys/ACCC4CF8.asc \
    || die "could not fetch the PGDG signing key"
echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] \
https://apt.postgresql.org/pub/repos/apt $(. /etc/os-release && echo "$VERSION_CODENAME")-pgdg main" \
    > /etc/apt/sources.list.d/pgdg.list
apt-get update -qq

apt-get install -y -qq \
    "${PY}" "${PY}-venv" "${PY}-dev" \
    build-essential libpq-dev postgresql-client-17 \
    curl ca-certificates unzip git jq
ok "installed; $(run "$PY" --version)"

# Prove the client is new enough, rather than trusting the package name -- an
# apt operation months from now can downgrade it.
pg_major=$(pg_dump --version | sed -E 's/.*[^0-9]([0-9]+)\.[0-9]+.*/\1/')
[ -n "$pg_major" ] && [ "$pg_major" -ge 17 ] \
    || die "pg_dump is v${pg_major:-unknown}; it must be >= 17 or it will refuse the RDS server"
ok "pg_dump is v${pg_major}"

# The project declares requires-python >=3.11. This codebase has already been
# bitten once by a construct that was a SyntaxError on 3.11 and legal on 3.14,
# invisible because the development interpreter was the newer one -- so the
# version the suite runs on here is load-bearing, not incidental.
"$PY" -c 'import sys; assert sys.version_info >= (3, 11), sys.version' \
    || die "$PY is older than 3.11"

# ---------------------------------------------------------------- users
step 2 "Service accounts"
# No login shell, no home directory, no password. These accounts exist to own a
# process and nothing else.
id ramos >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin ramos
id cloudflared >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin cloudflared

# A THIRD account, and it is a security boundary rather than tidiness.
#
# `ramos_backup` is a BYPASSRLS database role: its credential reads every
# tenant's rows unscoped, which is strictly more than the application itself
# can do (`ramos_app` is NOBYPASSRLS). If the internet-facing process could read
# that credential off its own disk, the S3 permission split -- PutObject but
# never GetObject -- would be worth nothing: a compromise would not need the
# backups, it would open a direct unscoped connection and take a live copy.
id ramosbackup >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin ramosbackup
ok "ramos, cloudflared, ramosbackup"

# ---------------------------------------------------------------- filesystem
step 3 "Directories and permissions"
#
# This replaces the `icacls` block from the Windows deployment. The property
# being enforced is the same one: on the filesystem, the tenant separation of
# the Bloomberg master workbooks is the operating system's, because Postgres
# row-level security has no jurisdiction over a directory.
#
# 0700 owned by ramos. Not 0750 with a group: nothing else needs to read these,
# and a group that exists is a group somebody gets added to.
install -d -o ramos -g ramos -m 0700 /var/lib/ramos
install -d -o ramos -g ramos -m 0700 "$DATA_DIR"
install -d -o root  -g root  -m 0755 /etc/ramos
# 0750 root:cloudflared. THE DIRECTORY IS CREATED HERE; THE TOKEN INSIDE IT IS
# NOT, and that is deliberate rather than unfinished.
#
# The Cloudflare tunnel is remotely managed: the connector authenticates with a
# bearer token an operator copies out of the Cloudflare dashboard into
# /etc/cloudflared/tunnel-token, 0640 root:cloudflared. That token can serve
# traffic on the public hostname. There is nowhere on a fresh instance for this
# script to obtain one, and inventing a source -- a file in the repository, an
# SSM parameter, a generated value -- would either put a bearer credential in
# Git or distribute one through a channel nobody authorised. Same refusal, and
# the same reason, as /etc/ramos/backup.env in step 8.
#
# Root owns the token so the connector cannot rewrite its own credential; the
# cloudflared group reads it. README.md step 9.
install -d -o root  -g cloudflared -m 0750 /etc/cloudflared

# The backup user's own tree. 0700 and NOT under /var/lib/ramos: a dump written
# where the `ramos` user can read it is every tenant's rows sitting beside the
# process most likely to be compromised.
install -d -o ramosbackup -g ramosbackup -m 0700 /var/lib/ramos-backups
ok "$DATA_DIR is 0700 ramos:ramos; /var/lib/ramos-backups is 0700 ramosbackup"

# Prove it, rather than trusting that `install` did what was asked. This is the
# replacement for the Windows `icacls` block, and icacls is precisely the tool
# that taught this codebase to read state back: it exits non-zero having changed
# nothing while printing "Successfully processed 0 files".
mode=$(stat -c '%a %U' "$DATA_DIR")
[ "$mode" = "700 ramos" ] || die "$DATA_DIR is '$mode', expected '700 ramos'"
mode=$(stat -c '%a %U' /var/lib/ramos-backups)
[ "$mode" = "700 ramosbackup" ] || die "/var/lib/ramos-backups is '$mode', expected '700 ramosbackup'"
sudo -u ramos test -r /var/lib/ramos-backups \
    && die "the ramos user can read /var/lib/ramos-backups; the backup boundary is not in place"
ok "verified: the application user cannot read the backup directory"

# /opt/ramos is code. The service mounts it read-only anyway
# (ProtectSystem=strict), but a deploy user that cannot be tricked into writing
# it is one layer further back.
chown -R root:root "$REPO"
find "$REPO" -type d -exec chmod 755 {} +
find "$REPO" -type f -exec chmod 644 {} +

# THE 0644 SWEEP ABOVE STRIPS +x FROM EVERYTHING, so the entry points have to be
# put back -- and they are named rather than globbed. `chmod 755 */*.sh` was the
# previous form and it is wrong in both directions: it would mark a future
# helper or library .sh executable without anyone deciding that, and it silently
# does nothing at all if a script is ever renamed or moved out of this directory.
#
# These four are the scripts something EXECUTES. The first two are the ones that
# must be executable or a unit fails outright, because systemd runs them with no
# interpreter in front:
#
#     ramos-backup.service   ExecStart=... /opt/ramos/deploy/aws/backup-logical.sh
#     ramos-secrets.service  ExecStart=/opt/ramos/deploy/aws/fetch-secrets.sh
#
# verify-rls-backup.sh is invoked directly in its own USAGE block, and
# bootstrap.sh is documented as `bash bootstrap.sh` but carries a shebang and is
# the tree's top-level entry point -- relying on a README spelling the
# interpreter is not a permission model.
ENTRY_POINTS="backup-logical.sh fetch-secrets.sh verify-rls-backup.sh bootstrap.sh"
for _s in $ENTRY_POINTS; do
    [ -f "$REPO/deploy/aws/$_s" ] \
        || die "$REPO/deploy/aws/$_s is missing from this artifact"
    chmod 755 "$REPO/deploy/aws/$_s"
done

# And verified, not assumed. This is the exact defect that reached production:
# the artifact carried backup-logical.sh at 0644 because it was committed 0644,
# `tar xzf` faithfully reproduced that over /opt/ramos on an update, and
# ramos-backup.service then failed every night on a permission fault that read
# like a missing file. A chmod whose result nobody checks is how it stayed
# invisible; `test -x` is the check.
for _s in $ENTRY_POINTS; do
    [ -x "$REPO/deploy/aws/$_s" ] \
        || die "$REPO/deploy/aws/$_s is not executable after chmod -- refusing to continue"
done
ok "$REPO is root-owned and world-readable; entry points are executable"

# ---------------------------------------------------------------- python env
step 4 "Virtual environment and dependencies"
if [ ! -x "$REPO/venv/bin/python" ]; then
    "$PY" -m venv "$REPO/venv"
fi
"$REPO/venv/bin/python" -m pip install --quiet --upgrade pip

# From the LOCK, then the application with --no-deps. That second flag is what
# makes the lock binding rather than advisory: without it pip re-resolves the
# open-ended ranges in pyproject.toml and installs whatever is newest today.
"$REPO/venv/bin/python" -m pip install --quiet -r "$REPO/requirements-production.txt"
"$REPO/venv/bin/python" -m pip install --quiet --no-deps -e "$REPO/services/analytics"
ok "installed from requirements-production.txt"

# The ARM check. Every wheel in the lock publishes an aarch64 build, but that is
# a claim about PyPI on the day this was written, not a measurement of today.
"$REPO/venv/bin/python" - <<'PY' || die "a dependency failed to import -- if this is aarch64, redeploy on t3.medium (x86)"
import importlib, platform, sys
mods = ["psycopg", "fastapi", "uvicorn", "starlette", "argon2", "openpyxl", "httpx", "truststore"]
for m in mods:
    importlib.import_module(m)
print(f"      all {len(mods)} imported on {platform.machine()} / {platform.python_version()}")
PY

# Precompile bytecode NOW, while the filesystem is still writable.
#
# ramos.service sets ProtectSystem=strict, which makes /opt/ramos read-only for
# the service -- and the application is installed with `pip install -e`, so its
# own modules have no `.pyc` until something imports them. CPython does not
# error on an unwritable __pycache__; it silently recompiles every module on
# every start, forever. Invisible, and it makes a restart slower than it should
# be for a reason nothing reports.
#
# `|| true` because compileall exits non-zero if ANY file fails to compile, and
# a dependency shipping a Python-2 or otherwise unparseable sample file is not a
# reason to fail provisioning. The imports above are what proves the code that
# matters is sound.
"$REPO/venv/bin/python" -m compileall -q "$REPO/services/analytics/src" >/dev/null 2>&1 || true
pyc=$(find "$REPO/services/analytics/src" -name '*.pyc' | wc -l)
[ "$pyc" -gt 100 ] || die "only ${pyc} bytecode files were written; the service would recompile on every start"
ok "precompiled ${pyc} modules"

# ---------------------------------------------------------------- RDS CA
step 5 "RDS certificate bundle"
# sslmode=verify-full in DATABASE_URL needs a root the client trusts. Without
# this file libpq cannot verify the server and `verify-full` fails closed --
# which is the correct direction, and reads as "the database is down".
CA=/etc/ramos/rds-ca.pem
if [ ! -s "$CA" ]; then
    curl -fsS --max-time 30 -o "$CA" \
        https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem \
        || die "could not download the RDS CA bundle"
fi
chmod 0644 "$CA"

# Structural, not a substring. `[ ! -s ]` above only catches an EMPTY file, and
# `grep -q "BEGIN CERTIFICATE"` only proves that string appears somewhere -- a
# download truncated partway through the first certificate satisfies both, then
# defers the real failure to a `sslmode=verify-full` handshake error at
# application startup, which reads as "the database is down".
begins=$(grep -c -- "-----BEGIN CERTIFICATE-----" "$CA" || true)
ends=$(grep -c -- "-----END CERTIFICATE-----" "$CA" || true)
[ "$begins" -ge 1 ] || die "$CA contains no certificate; delete it and re-run"
[ "$begins" -eq "$ends" ] \
    || die "$CA has ${begins} BEGIN and ${ends} END markers -- it is truncated. Delete it and re-run."
# And let openssl agree that the first one actually parses.
openssl x509 -in "$CA" -noout -subject >/dev/null 2>&1 \
    || die "$CA does not parse as a certificate"
ok "$CA (${begins} certificates, parses)"

# ---------------------------------------------------------------- aws cli
step 6 "AWS CLI"
if ! command -v aws >/dev/null 2>&1; then
    arch=$(uname -m)
    case "$arch" in
        aarch64) url=https://awscli.amazonaws.com/awscli-exe-linux-aarch64.zip ;;
        x86_64)  url=https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip ;;
        *) die "unknown architecture $arch" ;;
    esac
    tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
    curl -fsS --max-time 120 -o "$tmp/awscli.zip" "$url"
    unzip -q "$tmp/awscli.zip" -d "$tmp"
    "$tmp/aws/install" --update >/dev/null
    rm -rf "$tmp"; trap - EXIT
fi
ok "$(run aws --version)"

# ---------------------------------------------------------------- cloudflared
step 7 "cloudflared"
if ! command -v cloudflared >/dev/null 2>&1; then
    arch=$(dpkg --print-architecture)
    curl -fsS --max-time 120 -o /tmp/cloudflared.deb \
        "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${arch}.deb"
    dpkg -i /tmp/cloudflared.deb
    rm -f /tmp/cloudflared.deb
fi
ok "$(run cloudflared --version)"

# ------------------------------------------------------ the tunnel token
#
# REPORTED, NEVER WRITTEN. This script must not create, fetch, overwrite or
# repair $TUNNEL_TOKEN. It reads the state and says what it found, so a first
# provisioning ends knowing whether the tunnel can start -- rather than an
# operator enabling cloudflared and reading a connector error that looks like a
# network fault.
#
# NOT a die(). cloudflared is installed but NOT enabled by this script, and the
# token is legitimately absent on a fresh host until step 9. Failing here would
# turn a prerequisite into an ordering trap.
if [ -e "$TUNNEL_TOKEN" ]; then
    # Permissions are READ BACK, never set. A token this script did not create
    # is one it does not own, and silently re-moding another process's
    # credential is how a repair becomes an incident.
    tmode=$(stat -c '%a %U %G' "$TUNNEL_TOKEN")
    if [ "$tmode" = "640 root cloudflared" ]; then
        ok "$TUNNEL_TOKEN present, 0640 root:cloudflared"
    else
        warn "$TUNNEL_TOKEN is '$tmode', expected '640 root cloudflared'. Fix it by hand -- this script will not re-mode a credential it did not create."
    fi
    sudo -u cloudflared test -r "$TUNNEL_TOKEN" \
        || warn "the cloudflared user cannot read $TUNNEL_TOKEN; the tunnel will not start"
else
    warn "$TUNNEL_TOKEN is absent -- the tunnel cannot start until it is provisioned (README.md step 9). This script does NOT create it: it is a bearer credential for the public hostname and there is no source for it here."
fi

# ---------------------------------------------------------------- units
step 8 "systemd units"
install -m 0644 "$REPO/deploy/aws/ramos-secrets.service" /etc/systemd/system/
install -m 0644 "$REPO/deploy/aws/ramos.service"         /etc/systemd/system/
install -m 0644 "$REPO/deploy/aws/cloudflared.service"   /etc/systemd/system/

# The SECONDARY backup's unit and its timer. INSTALLED, NOT ENABLED and NOT
# STARTED -- like everything else in this step, and for a stronger reason here:
# the service refuses to run without /etc/ramos/backup.env, which this script
# deliberately does not create. That file holds the ramos_backup credential,
# and there is nowhere on a fresh instance for this script to obtain one from
# without either inventing a password or reusing another role's. Both are
# refused; an operator writes it once, per README.md step 12.
#
# NOT PUT IN SSM ALONGSIDE THE OTHER THREE SECRETS, and the reason is
# structural rather than a preference. There is ONE instance role, shared by
# every OS user on this host, and its grant is on parameter/ramos/production/*
# -- so any parameter under that prefix is readable by the `ramos` user through
# IMDS, with one `aws ssm get-parameter` call. IAM cannot distinguish OS users.
# Fetching this credential the way fetch-secrets.sh fetches the others would
# therefore hand the internet-facing process a BYPASSRLS key to every tenant's
# rows, which is precisely the boundary the ramosbackup account exists to draw.
install -m 0644 "$REPO/deploy/aws/ramos-backup.service"  /etc/systemd/system/
install -m 0644 "$REPO/deploy/aws/ramos-backup.timer"    /etc/systemd/system/

systemctl daemon-reload
ok "installed (not started -- configuration comes first)"

if [ ! -f /etc/ramos/production.env ]; then
    install -m 0644 -o root -g root \
        "$REPO/deploy/aws/production.env.example" /etc/ramos/production.env
    ok "seeded /etc/ramos/production.env -- YOU MUST SET THE HOSTNAME IN IT"
fi

# ---------------------------------------------------------------- cloudwatch
step 9 "CloudWatch agent"
# `dpkg -l <pkg>` exits 0 for ANY package dpkg knows about, including one in
# `rc` state -- removed, config files remaining. A previously-removed-but-not-
# purged agent would satisfy that gate and never be reinstalled. `^ii` is the
# only state that means installed. Same class of bug as icacls answering a
# weaker question than the one being asked.
if ! dpkg -l amazon-cloudwatch-agent 2>/dev/null | grep -q '^ii'; then
    arch=$(dpkg --print-architecture)
    curl -fsS --max-time 120 -o /tmp/cwa.deb \
        "https://amazoncloudwatch-agent.s3.amazonaws.com/ubuntu/${arch}/latest/amazon-cloudwatch-agent.deb"
    dpkg -i -E /tmp/cwa.deb
    rm -f /tmp/cwa.deb
fi
# ------------------------------------------------------ the log cwagent reads
#
# THE AGENT COULD NOT READ A SINGLE LOG FILE IN PRODUCTION, and the check that
# used to stand here could not see it. It asked whether /var/log/syslog exists
# and is non-empty. It does and it is. The question that mattered was whether
# the unprivileged `cwagent` user can READ it, and it cannot:
#
#   /var/log/syslog                       0640 syslog:adm  -- cwagent is not in adm
#   /var/log/amazon/ssm/                  0700 root:root   -- cwagent cannot traverse
#
# so /ramos/app had zero log streams for the life of the deployment while the
# agent's own log repeated "Failed to tail file /var/log/syslog: permission
# denied". Exactly the icacls failure this script is full of warnings about: the
# check asked a weaker question than the one that decided the outcome.
#
# THE REPAIR IS NOT TO WIDEN THOSE. Adding cwagent to `adm` would buy one file
# by granting a daemon read of auth.log and every other adm-group log on the
# host; chmod on /var/log/amazon fights the SSM agent's own design and would be
# undone by its next package update. Instead rsyslog -- which already receives
# every journal line, which is how ramos.service's output reaches
# /var/log/syslog today -- writes the lines this deployment actually wants into
# ONE file whose group is cwagent. The agent reads that and nothing else.
install -d -o syslog -g cwagent -m 0750 /var/log/ramos

# AND THE FILE ITSELF IS CREATED HERE, BY ROOT, NOT BY RSYSLOG.
#
# The `fileOwner`/`fileGroup` directives in the drop-in below look like they
# handle this, and for the DIRECTORY they would. For the file they do not:
# rsyslog drops privileges to syslog:syslog before that action ever runs, and a
# process running as syslog cannot chown a file into a group it is not in. On
# Ubuntu 24.04 production the first creation therefore failed with
#
#     omfile: chown for file '/var/log/ramos/app.log' failed:
#     Operation not permitted
#
# leaving `-rw-r----- syslog:syslog`, which cwagent cannot read. The directory
# was right, the rotation contract was right, and the one file the agent tails
# was wrong.
#
# The asymmetry with logrotate is the whole lesson: `create 0640 syslog cwagent`
# in /etc/logrotate.d/ramos works because LOGROTATE RUNS AS ROOT. Only the very
# first creation is exposed, which is why every rotation afterwards is correct
# and why this survived review -- the defect lives in a window one file wide and
# one boot long.
#
# touch, not `install`: this must be idempotent across an interrupted first
# provisioning, and `install` would truncate a log that already has lines in it.
# touch creates an empty file when absent and changes nothing but the timestamp
# when present; the chown/chmod then assert the ownership either way. Done
# BEFORE `systemctl restart rsyslog` below, so rsyslog opens a file that is
# already correct rather than trying to create one it cannot.
touch /var/log/ramos/app.log
chown syslog:cwagent /var/log/ramos/app.log
chmod 0640 /var/log/ramos/app.log

cat > /etc/rsyslog.d/49-ramos.conf <<'RSYSLOG'
# Ramos -> CloudWatch. Installed by deploy/aws/bootstrap.sh; the reasoning is in
# deploy/aws/cloudwatch-agent.md. Edit it there, not here: this file is
# overwritten on every bootstrap run.
#
# fileGroup=cwagent is the whole point. It gives the CloudWatch agent read
# access to this one file instead of putting it in `adm`, which would grant it
# every other log on the host including auth.log.
#
# No `stop`: these lines still reach /var/log/syslog exactly as before, so
# nothing about the host's own logging changes.
#
# THE THIRD CLAUSE IS NARROW ON PURPOSE. What it is for is the one thing the
# first two cannot show: why the application STOPPED. ramos.service runs under
# MemoryMax=1500M, and when the kernel OOM-kills a worker the line comes from
# `kernel`, and systemd's "a process of this unit has been killed by the OOM
# killer" comes from `systemd` -- neither carries the `ramos` identifier, so
# without this the log group would show the application going quiet and never
# say why.
#
# It matches on the UNIT NAMES rather than on severity. An earlier draft took
# every message of severity err-or-higher from any facility, which would have
# swept unrelated daemon failures -- cron, apt, sshd -- into a log group called
# /ramos/app. Breadth is not the goal; explaining a Ramos failure is, and a
# group whose name stops describing its contents is the defect this repair is
# also fixing.
if ($programname == "ramos")
   or ($programname == "cloudflared")
   or (($programname == "systemd" or $programname == "kernel")
       and ($msg contains "ramos.service"
            or $msg contains "ramos-secrets.service"
            or $msg contains "cloudflared.service"))
then {
    action(type="omfile"
           file="/var/log/ramos/app.log"
           fileOwner="syslog"
           fileGroup="cwagent"
           fileCreateMode="0640"
           dirCreateMode="0750")
}
RSYSLOG

# Why matching the unit name catches an OOM rather than missing it: a
# MemoryMax= breach is a CGROUP OOM, and the kernel's line names the victim's
# cgroup -- `oom_memcg=/system.slice/ramos.service`, `task_memcg=...` -- so
# "ramos.service" is in the message text. A host-wide OOM names the victim's
# cgroup in `task_memcg` for the same reason. ramos-secrets.service is included
# because a failure there is why Ramos would not start at all.

cat > /etc/logrotate.d/ramos <<'LOGROTATE'
/var/log/ramos/app.log {
    daily
    rotate 7
    missingok
    notifempty
    compress
    delaycompress
    # `create` NAMES THE GROUP, and it has to. Without it the first rotation
    # recreates the file from rsyslog's defaults as 0640 syslog:adm, the agent
    # loses access at midnight on day one, and the only symptom is a log group
    # that stops updating.
    create 0640 syslog cwagent
    sharedscripts
    postrotate
        /usr/lib/rsyslog/rsyslog-rotate 2>/dev/null || systemctl kill -s HUP rsyslog.service
    endscript
}
LOGROTATE

rsyslogd -N1 >/dev/null 2>&1 \
    || die "the rsyslog drop-in is invalid; check it with: rsyslogd -N1"
systemctl restart rsyslog
systemctl is-active --quiet rsyslog \
    || die "rsyslog is not running, so no logs reach CloudWatch: systemctl status rsyslog"

install -m 0644 "$REPO/deploy/aws/cloudwatch-agent.json" \
    /opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json
/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
    -a fetch-config -m ec2 -s \
    -c file:/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json >/dev/null \
    || die "the CloudWatch agent refused its configuration"

# "Installed and told to start" is not "running". The -ctl wrapper returning 0
# says its own invocation worked, not that the daemon survived parsing the
# config. Ask systemd.
systemctl is-active --quiet amazon-cloudwatch-agent \
    || die "the CloudWatch agent is not running: journalctl -u amazon-cloudwatch-agent"

# And the log source has to exist AND BE READABLE BY THE AGENT. The check this
# replaced tested only the first half, against /var/log/syslog, and passed for
# the whole life of a deployment whose log group never received a single line.
#
# One marker line, then read the file back as cwagent itself. Both halves are
# needed: rsyslog may be running and never have matched the rule, or may have
# written a file the agent cannot open.
logger -t ramos "bootstrap: verifying the rsyslog -> CloudWatch agent log path"
for _ in $(seq 1 20); do
    [ -s /var/log/ramos/app.log ] && break
    sleep 0.5
done
[ -s /var/log/ramos/app.log ] \
    || die "rsyslog wrote nothing to /var/log/ramos/app.log. journald->rsyslog forwarding may be off: systemctl status rsyslog; journalctl -t ramos -n 5"

# THE QUESTION THE OLD CHECK DID NOT ASK. Not "does the file exist" but "can the
# user that will tail it open it". `sudo -u` runs the binary directly rather
# than through a login shell, so cwagent's nologin shell does not matter -- the
# same form this script already uses to prove the ramos user CANNOT read the
# backup directory.
sudo -u cwagent test -x /var/log/ramos \
    || die "the cwagent user cannot traverse /var/log/ramos; the agent will tail nothing"
sudo -u cwagent test -r /var/log/ramos/app.log \
    || die "the cwagent user cannot read /var/log/ramos/app.log; the agent will tail nothing"
ok "agent is running; cwagent can read /var/log/ramos/app.log; disk and memory metrics are shipping"

# ---------------------------------------------------------------- done
cat <<EOF

$(printf '\033[32m')Base provisioning complete.$(printf '\033[0m')

The instance CANNOT serve yet, deliberately. Four things need a human:

  1. /etc/ramos/production.env       -- set RAMOS_ALLOWED_HOSTS to the real
                                        hostname. The application refuses to
                                        start while the placeholder is there.

  2. SSM parameters                  -- /ramos/production/RAMOS_SESSION_SECRET
                                        /ramos/production/DATABASE_URL
                                        /ramos/production/UW_API_KEY
                                        (README.md step 6)

  3. Database roles and migrations   -- README.md steps 5 and 7. Run the
                                        migrations as ramos_owner, never as
                                        the RDS master user: the tables must
                                        not end up owned by the master.

  4. The Cloudflare tunnel           -- README.md step 9. The connector
                                        reads /etc/cloudflared/tunnel-token,
                                        0640 root:cloudflared, copied from the
                                        Cloudflare dashboard. It is NOT in the
                                        artifact and is NOT created above.

Then:  systemctl enable --now ramos-secrets ramos cloudflared
Check: curl -sS localhost:8000/api/health     (expect {"status":"ok"})
EOF
