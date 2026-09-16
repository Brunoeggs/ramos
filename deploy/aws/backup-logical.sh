#!/usr/bin/env bash
#
# The SECONDARY backup: a logical pg_dump to S3, for portability.
#
# READ THIS FIRST -- IT IS NOT THE PRIMARY BACKUP.
#
# On RDS the primary backup is the automated snapshot plus point-in-time
# recovery, which operate at the storage layer. They are not affected by row-
# level security, need no role, and restore the whole instance to any second in
# the retention window. Nothing here replaces them, and if this script has never
# run the database is still backed up.
#
# What this adds is the one thing a snapshot cannot: a file you can restore
# ANYWHERE -- a laptop, a different account, a different cloud, Postgres on
# bare metal. An RDS snapshot can only ever become another RDS instance in the
# same account. That is the whole argument for running this, and it is why it
# lives here rather than being deleted as redundant.
#
# THE RLS TRAP, WHICH IS WHY THIS SCRIPT EXISTS AT ALL RATHER THAN A ONE-LINER.
#
#   `FORCE ROW LEVEL SECURITY` binds the table's OWNER too -- that is the point
#   of it, and it is what makes tenant isolation hold. So `pg_dump` as
#   ramos_owner fails outright:
#
#       ERROR: query would be affected by row-level security policy
#              for table "activity_event"
#
#   The fix is a third role, ramos_backup, SELECT-only with BYPASSRLS. Reading
#   every tenant's rows is exactly and only what a backup does.
#
#   The trap NEXT to it is `pg_dump --enable-row-security`, which makes the
#   error go away and is the worst thing you could do. It does not grant
#   access; it dumps only the rows the connecting role can currently SEE, which
#   with no tenant scope set is NONE of them. And it exits zero. You get a file
#   of the right shape containing no client data, and find out at restore time.
#   This script never passes that flag and refuses if it detects the refusal.
#
# WHO THIS RUNS AS, AND WHY IT IS NOT THE APPLICATION USER.
#
#   `ramos_backup` is a BYPASSRLS database role. Its credential is therefore a
#   key to every tenant's rows, unscoped -- strictly more powerful than anything
#   the application itself holds, since `ramos_app` is NOBYPASSRLS and sees only
#   what the connection's tenant scope allows.
#
#   So it must not be readable by the internet-facing process. This runs as
#   **ramosbackup**, a separate system user; /etc/ramos/backup.env is 0600
#   ramosbackup:ramosbackup, and /var/lib/ramos-backups is 0700 ramosbackup.
#   The `ramos` user can read neither.
#
#   That distinction is what makes the S3 permission split worth anything. The
#   instance role can PutObject and deliberately cannot GetObject or
#   DeleteObject -- but if a web-application compromise could simply read this
#   credential off the disk it runs on, it would not need S3 at all: it would
#   open a direct unscoped connection and take a *live* copy rather than last
#   night's. Splitting the IAM permission while sharing the OS user defends
#   against an attacker holding only AWS credentials, which is the narrower and
#   less likely case.
#
#   Stronger still, and the right answer if N2 goes the other way: run backups
#   off this instance entirely, or use `aws rds start-export-task`, which needs
#   no BYPASSRLS credential on any host.
#
# USAGE
#     # as ramosbackup, from /etc/ramos/backup.env
#     export RAMOS_BACKUP_URL='postgresql://ramos_backup:...@<rds>:5432/ramos?sslmode=verify-full&sslrootcert=/etc/ramos/rds-ca.pem'
#     export RAMOS_BACKUP_BUCKET='ramos-backups-123456789012-us-east-2'
#     export RAMOS_BACKUP_KMS_KEY_ID='arn:aws:kms:us-east-2:123456789012:key/<uuid>'
#     deploy/aws/backup-logical.sh
#
# SCHEDULING: a systemd timer, not cron -- see README.md step 11.

set -euo pipefail

BUCKET="${RAMOS_BACKUP_BUCKET:-}"
URL="${RAMOS_BACKUP_URL:-}"
PREFIX="${RAMOS_BACKUP_PREFIX:-postgres}"

# The CMK the bucket policy insists on. Its ARN is the stack's `KmsKeyArn`
# output, and it reaches this script the same way the bucket name does -- through
# /etc/ramos/backup.env -- rather than being written into this file, which would
# make the script account-specific and untestable anywhere else.
KMS_KEY_ID="${RAMOS_BACKUP_KMS_KEY_ID:-}"

# NOT under /var/lib/ramos. That directory is the application's, readable by the
# `ramos` user -- and a dump there is every tenant's rows, RLS-bypassed, in one
# flat file, sitting where a compromise of the internet-facing process can read
# it without any database access at all. This path belongs to `ramosbackup`,
# 0700, and the `ramos` user cannot enter it.
KEEP_LOCAL="${RAMOS_BACKUP_KEEP_LOCAL:-/var/lib/ramos-backups}"

log()  { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }
die()  { printf '%s \033[31m%s\033[0m\n' "$(date -u +%FT%TZ)" "$*" >&2; exit 1; }

[ -n "$URL" ]    || die "RAMOS_BACKUP_URL is not set. It must name ramos_backup, NOT ramos_app -- the runtime role cannot dump and would produce the RLS refusal below."
[ -n "$BUCKET" ] || die "RAMOS_BACKUP_BUCKET is not set."
# REQUIRED, not optional-with-a-fallback. Omitting the key is exactly the defect
# this refusal exists to prevent (see the upload block), and a fallback that
# silently reproduces it would be worse than no check at all. Get it from:
#   aws cloudformation describe-stacks --stack-name ramos-production \
#     --query "Stacks[0].Outputs[?OutputKey=='KmsKeyArn'].OutputValue" --output text
[ -n "$KMS_KEY_ID" ] || die "RAMOS_BACKUP_KMS_KEY_ID is not set. It must be the stack's KmsKeyArn output; the bucket policy denies a PutObject encrypted under any other key."
command -v pg_dump >/dev/null || die "pg_dump not found. Ubuntu 24.04's own repos stop at postgresql-client-16, which REFUSES a v17 server -- install postgresql-client-17 from PGDG; bootstrap.sh does this."
command -v psql >/dev/null    || die "psql not found (same package as pg_dump)"
command -v aws >/dev/null     || die "the AWS CLI is not installed"

# The client must not be older than the server. pg_dump REFUSES a server whose
# major version is newer than its own -- a hard error, not a warning, and it
# would make this script fail every night from the first one. Checked here
# rather than trusted from bootstrap.sh, because the package can be downgraded
# by an unrelated apt operation months later.
#
# BOTH SIDES OF THIS COMPARISON WERE WRONG IN PRODUCTION, and each was wrong in
# a way that still produced a confident number, which is why it read as a real
# refusal rather than as a parsing fault:
#
#   client: `sed -E 's/.*[^0-9]([0-9]+)\.[0-9]+.*/\1/'` -- the leading `.*` is
#     GREEDY, so on
#         pg_dump (PostgreSQL) 17.11 (Ubuntu 17.11-1.pgdg24.04+2)
#     it ran to the far right and matched the LAST `<non-digit><digits>.<digits>`
#     in the line, which is the Ubuntu packaging suffix `pgdg24.04`. It reported
#     the client as **v24**. Any distribution whose package string ends in
#     something version-shaped could move that number, and none of it has
#     anything to do with PostgreSQL.
#
#   server: `SHOW server_version_num` returns 170011 for 17.11, and `${x%??}`
#     chops two CHARACTERS off the end, giving **1700**. That happens to be
#     right for no release at all: the modern encoding is major*10000 + minor,
#     so the major is the quotient by 10000, not the string minus two digits.
#
#   Together they produced "pg_dump is v24 and the server is v1700", a guard
#   firing on two numbers that were never versions, every night.
#
# The two conversions below are therefore anchored and arithmetic rather than
# greedy and textual, and they are FUNCTIONS so the suite can run them against
# the real strings instead of asserting on the text of this comment.

# --- pg version helpers (regression-tested; see test_backup_versions.py) -----

# A single comparable integer for a PostgreSQL version, correct across the 10.0
# encoding change:  >=10 -> major*100  (17 -> 1700);  <10 -> major*100 + minor
# (9.6 -> 906). One scale, so 906 < 1000 < 1700 orders correctly and a pre-10
# client is never accidentally read as newer than a modern server.
pg_version_key() {
    _major=$1
    _minor=${2:-0}
    if [ "$_major" -ge 10 ]; then
        printf '%s\n' "$(( _major * 100 ))"
    else
        printf '%s\n' "$(( _major * 100 + _minor ))"
    fi
}

# `pg_dump --version` prints exactly: "pg_dump (PostgreSQL) <version>[ ...]".
# ANCHORED AT THE START and at the literal "(PostgreSQL) ", so everything after
# the version -- the Ubuntu/PGDG suffix included -- is structurally incapable of
# reaching the capture. Returns the comparable key, or empty on anything that
# does not match, so a malformed string fails closed instead of yielding a digit
# it happened to find.
pg_client_key() {
    _v=$(printf '%s\n' "$1" \
        | sed -n -E 's/^pg_dump \(PostgreSQL\) ([0-9]+)(\.([0-9]+))?.*$/\1 \3/p')
    [ -n "$_v" ] || return 0
    # shellcheck disable=SC2086
    set -- $_v
    pg_version_key "$1" "${2:-0}"
}

# `SHOW server_version_num` is the authoritative integer the server reports for
# itself -- no locale, no beta/rc suffix, no distribution string. Decoded by
# arithmetic: 170011 -> 17.11 -> 1700; 90603 -> 9.6.3 -> 906. Refuses anything
# that is not a plain unsigned integer.
pg_server_key() {
    # TRIMMED AT THE ENDS ONLY. `tr -d '[:space:]'` was the first version and it
    # deleted INTERNAL whitespace too, so "17 0011" -- two fields, or a value
    # psql never produced -- silently became 170011 and reported a confident
    # v17. Stripping what surrounds a value is hygiene; stripping what is inside
    # it is inventing one.
    _n=$(printf '%s' "$1" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
    case "$_n" in
        "" | *[!0-9]*) return 0 ;;
    esac
    pg_version_key "$(( _n / 10000 ))" "$(( _n / 100 % 100 ))"
}

# --- end pg version helpers -------------------------------------------------

client_raw=$(pg_dump --version) \
    || die "pg_dump --version failed; the client is not usable"
client_key=$(pg_client_key "$client_raw")
[ -n "$client_key" ] \
    || die "could not read a PostgreSQL version out of: ${client_raw}"

# -tA: tuples only, unaligned -- but psql still emits a trailing newline, and a
# stray space or CR would make the arithmetic below a syntax error rather than a
# version fault. pg_server_key strips whitespace and refuses non-digits.
server_raw=$(psql "$URL" -tAc 'SHOW server_version_num') \
    || die "cannot reach the database to check its version"
server_key=$(pg_server_key "$server_raw")
[ -n "$server_key" ] \
    || die "the server reported an unreadable server_version_num: '${server_raw}'"

# Reported in human form, because "v1700" in a log is how the old defect went
# unquestioned for as long as it did.
client_show=$(( client_key / 100 )); [ $(( client_key % 100 )) -eq 0 ] \
    || client_show="${client_show}.$(( client_key % 100 ))"
server_show=$(( server_key / 100 )); [ $(( server_key % 100 )) -eq 0 ] \
    || server_show="${server_show}.$(( server_key % 100 ))"

[ "$client_key" -ge "$server_key" ] \
    || die "pg_dump is v${client_show} and the server is v${server_show}. pg_dump refuses a newer server; install postgresql-client-${server_show} from PGDG."

# The dump must not be written where the application could read it.
install -d -m 0700 "$KEEP_LOCAL"

stamp=$(date -u +%Y%m%dT%H%M%SZ)
dump="${KEEP_LOCAL}/ramos-${stamp}.dump"
errfile=$(mktemp)
trap 'rm -f "$errfile"' EXIT

# --------------------------------------------------------------- the witness
#
# Chosen BEFORE the dump, and chosen for the property being tested.
#
# The row check below compares the archive against the live table. For that to
# detect an RLS-blanked dump, the table has to be one row-level security
# actually governs. A shared market-reference table like `price_bar` is NOT
# under FORCE RLS -- a dump blanked by RLS would still carry all 98,799 of its
# rows and the check would pass while every tenant table was empty.
#
# So: the FORCE-RLS table with the most rows, decided live rather than
# hardcoded, so it keeps being the right table as the schema changes.
#
# COUNTED EXACTLY, NOT FROM `reltuples`. The first version ordered by
# `c.reltuples`, which is a planner ESTIMATE refreshed by ANALYZE and freely
# stale. Measured on the development database: `activity_event` estimates 2,462
# rows and holds 0; `analysis_run` estimates 326 and holds 0. That ordering
# picked an EMPTY table, which lands in the `live_rows -eq 0` branch below and
# makes the whole check vacuous -- every night, silently, while logging a
# reassuring line about a witness.
#
# `query_to_xml` runs a real count(*) per table inside one statement. It is 27
# counts against an 85 MB database: milliseconds, once a night.
read -r witness live_rows <<<"$(psql "$URL" -tAc "
    SELECT relname || ' ' || cnt
      FROM (SELECT c.relname,
                   (xpath('/row/c/text()',
                          query_to_xml(format('SELECT count(*) AS c FROM %I.%I',
                                              n.nspname, c.relname),
                                       false, true, '')))[1]::text::bigint AS cnt
              FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'public'
               AND c.relkind = 'r'
               AND c.relforcerowsecurity) t
     ORDER BY cnt DESC, relname
     LIMIT 1")" || die "could not choose a witness table"
[ -n "$witness" ] || die "no table carries FORCE ROW LEVEL SECURITY. Either the migrations have not run, or RAMOS_BACKUP_URL points at the wrong database."
log "witness table: ${witness} (${live_rows} rows live)"

# --------------------------------------------------------------- the dump
#
# Custom format (-Fc): compressed, and restorable selectively with pg_restore.
# --no-owner and --no-privileges: the roles on a restore target are almost never
# the roles here, and a dump that insists on them fails at the first GRANT.
log "dumping"
if ! pg_dump "$URL" \
        --format=custom \
        --compress=9 \
        --no-owner \
        --no-privileges \
        --file="$dump" 2>"$errfile"; then
    if grep -q "row-level security" "$errfile"; then
        cat >&2 <<'EOF'

  pg_dump was refused by row-level security.

  RAMOS_BACKUP_URL is pointing at a role without BYPASSRLS -- almost certainly
  ramos_app or ramos_owner. FORCE ROW LEVEL SECURITY binds the owner too, so
  ownership is not enough.

  Create the backup role (as the RDS master user):

      CREATE ROLE ramos_backup LOGIN PASSWORD '...' BYPASSRLS;
      GRANT CONNECT ON DATABASE ramos TO ramos_backup;
      GRANT USAGE ON SCHEMA public TO ramos_backup;
      GRANT SELECT ON ALL TABLES IN SCHEMA public TO ramos_backup;
      ALTER DEFAULT PRIVILEGES IN SCHEMA public
          GRANT SELECT ON TABLES TO ramos_backup;

  Do NOT reach for --enable-row-security. It silences this error by dumping
  only the rows the connecting role can see -- none -- and exits zero. The
  row-count check below is what would catch that, and it should never have to.

EOF
        exit 1
    fi
    cat "$errfile" >&2
    die "pg_dump failed"
fi

bytes=$(stat -c %s "$dump") || die "the dump file disappeared"
log "dumped ${bytes} bytes"

# --------------------------------------------------------------- verify it
#
# THE ROW COUNT IS THE CHECK. The size and the table-of-contents are not.
#
# The first version of this script counted `TABLE DATA` entries in
# `pg_restore --list` and required at least 40. That proves the archive holds a
# data-loading step for 40 tables and NOTHING about rows: pg_dump emits a
# TABLE DATA entry for an empty table too. So a dump taken with
# --enable-row-security -- every table present, every table EMPTY, exit code
# zero, the precise failure this file spends fifteen lines warning about --
# passed that check, logged "verified: 50 tables with data", and uploaded. The
# size check did not help either: schema, indexes, policies and comments for
# 50 tables clear 100 KB on their own.
#
# So the archive is decoded and its rows are counted, for a table RLS governs.
toc=$(pg_restore --list "$dump" 2>&1) || die "the dump is not readable by pg_restore: $toc"

dumped_rows=$(pg_restore --data-only --table="$witness" -f - "$dump" 2>/dev/null \
    | awk '/^COPY /{inside=1; next} /^\\\.$/{inside=0} inside{n++} END{print n+0}')

if [ "$live_rows" -eq 0 ]; then
    # Nothing to prove. Say so, rather than reporting a verification that could
    # not have failed -- on a brand-new deployment every tenant table is empty.
    log "WARNING: ${witness} has no live rows, so the row check proves nothing about this dump"
else
    [ "$dumped_rows" -gt 0 ] \
        || die "the dump contains 0 rows of ${witness} but the table has ${live_rows} live. This is exactly what --enable-row-security produces. The local dump is kept at $dump."
    # 90%: rows can be deleted between the snapshot and this count. A real RLS
    # blanking is 0%, not 89%, so the floor does not need to be tight.
    floor=$(( live_rows * 9 / 10 ))
    [ "$dumped_rows" -ge "$floor" ] \
        || die "the dump has ${dumped_rows} rows of ${witness} against ${live_rows} live -- below the ${floor} floor. The local dump is kept at $dump."
    log "verified: ${dumped_rows}/${live_rows} rows of ${witness} are in the archive"
fi

# --------------------------------------------------------------- upload
key="${PREFIX}/$(date -u +%Y/%m)/ramos-${stamp}.dump"
log "uploading s3://${BUCKET}/${key}"
# THE KEY IS NAMED, AND `--sse aws:kms` ALONE WAS NOT ENOUGH. This failed in
# production against a correctly configured bucket, and the reasoning that put it
# here was wrong in a specific and worth-recording way.
#
#   The bucket policy's DenyWrongEncryptionKey uses StringNotEqualsIfExists on
#   `s3:x-amz-server-side-encryption-aws-kms-key-id`, and the comment beside it
#   in infrastructure.yaml argued that a request naming no key carries no such
#   condition key, so the Deny cannot fire and the request "falls through to the
#   bucket default", which is this same CMK.
#
#   The first half is right about IfExists and wrong about S3. Bucket default
#   encryption applies to a request that asks for NOTHING. A request that
#   explicitly states `x-amz-server-side-encryption: aws:kms` and names no key
#   does NOT inherit the bucket's CMK -- S3 resolves it to the AWS-managed
#   `aws/s3` key. So the condition key IS present on the request, IfExists does
#   not exempt it, it does not equal this stack's CMK, and the Deny fires:
#
#       An error occurred (AccessDenied) when calling the CreateMultipartUpload
#       operation: ... with an explicit deny in a resource-based policy.
#
#   "explicit deny in a RESOURCE-BASED policy" is the part that identifies it as
#   the bucket policy rather than a missing IAM grant, and it is why nothing in
#   the instance role needed changing.
#
# Naming the key removes the ambiguity entirely: the request states the CMK the
# policy requires, and it is the same key the role's kms:GenerateDataKey and
# kms:Decrypt grant already covers, so no permission is added by doing this.
aws s3 cp "$dump" "s3://${BUCKET}/${key}" \
    --only-show-errors \
    --sse aws:kms \
    --sse-kms-key-id "$KMS_KEY_ID" \
    || die "upload failed -- the local dump is kept at $dump"

# Confirm it arrived at the size it left. `aws s3 cp` exits zero on a completed
# multipart upload, and the one failure it does not surface is a partial object.
#
# `list-objects-v2`, NOT `head-object`: HeadObject has no IAM action of its own
# and is authorised by s3:GetObject, which this instance role deliberately does
# not have. Using head-object would have meant either a backup that reports
# failure on every successful night, or granting the instance read access to
# every tenant's data -- and the second is the trade nobody would have noticed
# being made.
remote=$(aws s3api list-objects-v2 --bucket "$BUCKET" --prefix "$key" \
    --query 'Contents[0].Size' --output text 2>/dev/null) \
    || die "uploaded, but the bucket cannot be listed -- verify manually"
[ "$remote" = "$bytes" ] \
    || die "uploaded object is ${remote} bytes but the local dump is ${bytes}"
log "confirmed ${remote} bytes in S3"

# --------------------------------------------------------------- prune local
# The S3 lifecycle rule that expired remote copies at 90 days went with the
# bucket when S3 was deferred out of phase 1 -- so it is a rule to RESTORE
# alongside the bucket, not one to rely on finding. The local copies are only a
# convenience for a same-day restore, so keep a week.
# `|| log` deliberately. The backup is already dumped, verified and confirmed
# in S3 by this point. A permission error on one week-old local file must not
# make systemd report the run as failed and send an operator to investigate a
# nightly backup that in fact succeeded.
find "$KEEP_LOCAL" -name 'ramos-*.dump' -mtime +7 -delete \
    || log "WARNING: could not prune old local dumps; the backup itself succeeded"
log "done"
cat <<EOF

  THIS RUN, IN THE THREE FACTS A RESTORE DRILL NEEDS

    archive     s3://${BUCKET}/${key}
    local copy  ${dump}
    witness     ${witness}  (${live_rows} rows live at dump time)

  RESTORE DRILL -- quarterly, and once before you trust any of this. A backup
  nobody has restored is a hypothesis.

  THE PROCEDURE IS deploy/aws/README.md SECTION 13, ON THE WORKSTATION. It is
  deliberately NOT reproduced here.

    This script used to print a runnable-looking drill with <rds-endpoint> and
    ramos_master:... placeholders in it. That was worse than printing nothing.
    A half-complete command is the kind a tired operator fills in from memory
    at the wrong moment -- and the two edits most likely to be made to it are
    the two that matter: dropping --exit-on-error, and pointing -d at a
    database whose name is one word from 'ramos'. The runbook carries the
    complete commands, the isolated-database guard and the cleanup; this
    carries only what the runbook cannot know, which is the three lines above.

  THE FOUR RULES, so that a drill improvised without the runbook is at least
  improvised against them:

    1. Restore into an ISOLATED database you name explicitly. Never into
       'ramos'. pg_restore --clean drops every object in whatever database it
       is pointed at.
    2. Pass --exit-on-error. Without it pg_restore reports every error and
       still EXITS ZERO, so a restore that half-worked reads as a success.
    3. Verify rows for a table RLS governs -- ${witness} above, not price_bar,
       which is shared market data and is not under FORCE RLS. Then verify the
       POLICIES came back: pg_policy, and pg_class.relforcerowsecurity. Row
       counts say the data arrived and nothing about whether tenant isolation
       did, and a database that lost its policies looks completely healthy.
    4. shred -u the dump afterwards, and drop only the database you named.

  DO NOT run the Ramos migration runner against a restored database, and DO
  NOT use REASSIGN OWNED. The first mutates the thing it was meant to verify;
  the second moves every object owned by a role in one irreversible statement,
  and the dump is --no-owner so there is nothing to reassign in the first place.

  The dump is every tenant's complete financial data, RLS-bypassed and
  decrypted, in one flat file. ${KEEP_LOCAL} is 0700 ramosbackup for that
  reason. Prefer drilling on this instance, which is hardened and has no other
  users, over a laptop.

EOF
