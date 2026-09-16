#!/usr/bin/env bash
#
# N2, settled by measurement: can `ramos_backup` obtain BYPASSRLS on RDS, and
# does a dump taken with it actually contain protected rows?
#
# Run this ONCE, against the real RDS instance, after the roles exist. It is
# read-mostly: it creates one role if asked to, and otherwise only reads. It
# writes a dump to a temp directory and deletes it.
#
# WHY THIS EXISTS RATHER THAN AN ANSWER IN A DOCUMENT.
#
#   `CREATE ROLE ... BYPASSRLS` normally requires a true superuser. The RDS
#   master user is `rds_superuser`, which is not one. Whether RDS permits the
#   grant is a fact about RDS, and every answer available from here is somebody
#   else's recollection of a version of RDS that may not be yours. So: ask the
#   instance.
#
# WHAT IT REFUSES TO DO, under any outcome:
#
#   - weaken FORCE ROW LEVEL SECURITY, even temporarily
#   - grant anything to ramos_app
#   - pass --enable-row-security to pg_dump
#   - report success without proving protected rows were captured
#
#   That last one is the point. `pg_dump --enable-row-security` produces a
#   structurally perfect archive containing NO rows and exits zero; a dump taken
#   by a role that silently lacks BYPASSRLS can do the same. Counting tables
#   proves nothing -- pg_dump writes a TABLE DATA entry for an empty table.
#   This script counts ROWS, for a table row-level security actually governs.
#
# USAGE
#     export RAMOS_ADMIN_URL='postgresql://ramos_master:...@<rds>:5432/ramos?sslmode=verify-full&sslrootcert=/etc/ramos/rds-ca.pem'
#     export RAMOS_BACKUP_URL='postgresql://ramos_backup:...@<rds>:5432/ramos?sslmode=verify-full&sslrootcert=/etc/ramos/rds-ca.pem'
#     deploy/aws/verify-rls-backup.sh
#
# EXIT CODES
#     0  BYPASSRLS works AND a dump provably captured protected rows
#        -> use the reviewed logical-backup architecture (backup-logical.sh)
#     2  BYPASSRLS is not obtainable on this instance
#        -> use the fallback: `aws rds start-export-task` (see the end of this
#           script and docs/deployment-aws.md)
#     1  something else went wrong; nothing was concluded

set -euo pipefail

ADMIN="${RAMOS_ADMIN_URL:-}"
BACKUP="${RAMOS_BACKUP_URL:-}"

c_ok=$'\033[32m'; c_bad=$'\033[31m'; c_warn=$'\033[33m'; c_off=$'\033[0m'
say()  { printf '%s\n' "$*"; }
ok()   { printf '  %sPASS%s  %s\n' "$c_ok" "$c_off" "$*"; }
bad()  { printf '  %sFAIL%s  %s\n' "$c_bad" "$c_off" "$*"; }
warn() { printf '  %s----%s  %s\n' "$c_warn" "$c_off" "$*"; }
die()  { printf '\n%sABORTED%s %s\n' "$c_bad" "$c_off" "$*" >&2; exit 1; }

[ -n "$ADMIN" ]  || die "RAMOS_ADMIN_URL is not set (the RDS master user)."
[ -n "$BACKUP" ] || die "RAMOS_BACKUP_URL is not set (the ramos_backup role)."
command -v psql    >/dev/null || die "psql not found"
command -v pg_dump >/dev/null || die "pg_dump not found"

q()      { psql "$1" -tAX -v ON_ERROR_STOP=1 -c "$2"; }
q_soft() { psql "$1" -tAX -c "$2" 2>&1; }

say ""
say "N2 -- can ramos_backup read every tenant's rows, and does a dump prove it?"
say "======================================================================="

# ---------------------------------------------------------------- 1. the server
say ""
say "[1] The instance"
server=$(q "$ADMIN" "SELECT version()") || die "cannot connect as the master user"
say "     $(printf '%s' "$server" | cut -c1-72)"
is_rds=$(q "$ADMIN" "SELECT count(*) FROM pg_roles WHERE rolname='rds_superuser'")
if [ "$is_rds" = "1" ]; then ok "this is RDS (rds_superuser exists)"; else warn "no rds_superuser role -- this looks like self-managed Postgres"; fi

master=$(q "$ADMIN" "SELECT current_user")
msuper=$(q "$ADMIN" "SELECT rolsuper FROM pg_roles WHERE rolname=current_user")
if [ "$msuper" = "t" ]; then
    warn "the master user IS a true superuser -- this is not the RDS constraint being tested"
else
    ok "master user '$master' is NOT a superuser, which is the RDS condition"
fi

# ------------------------------------------------------- 2. FORCE RLS is intact
say ""
say "[2] FORCE ROW LEVEL SECURITY is intact (nothing here weakens it)"
forced=$(q "$ADMIN" "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind='r' AND c.relforcerowsecurity")
if [ "$forced" -ge 20 ]; then ok "$forced tables carry FORCE ROW LEVEL SECURITY"
else die "only $forced tables force RLS -- expected ~27. Migrations may not have run. Refusing to draw a conclusion."; fi

# ------------------------------------------------------- 3. can BYPASSRLS exist
say ""
say "[3] Can this instance grant BYPASSRLS?"
exists=$(q "$ADMIN" "SELECT count(*) FROM pg_roles WHERE rolname='ramos_backup'")
if [ "$exists" = "1" ]; then
    has=$(q "$ADMIN" "SELECT rolbypassrls FROM pg_roles WHERE rolname='ramos_backup'")
    if [ "$has" = "t" ]; then
        ok "ramos_backup exists and already carries BYPASSRLS"
    else
        say "     ramos_backup exists WITHOUT BYPASSRLS; attempting to grant it"
        out=$(q_soft "$ADMIN" "ALTER ROLE ramos_backup BYPASSRLS")
        has=$(q "$ADMIN" "SELECT rolbypassrls FROM pg_roles WHERE rolname='ramos_backup'")
        if [ "$has" = "t" ]; then ok "granted"
        else
            bad "RDS refused the grant"
            say "     $(printf '%s' "$out" | head -2)"
            VERDICT=no
        fi
    fi
else
    die "ramos_backup does not exist. Create it first (README step 5), then re-run:
       CREATE ROLE ramos_backup LOGIN PASSWORD '...' BYPASSRLS;
     If THAT statement is the one RDS refuses, this script has its answer --
     re-run it after creating the role without BYPASSRLS and it will try ALTER."
fi

# The attribute being set is not the same as it working. Ask the role.
if [ "${VERDICT:-}" != "no" ]; then
    say ""
    say "[4] Does the attribute actually take effect?"
    # No tenant scope is set on this connection, so RLS would show zero rows.
    # A BYPASSRLS role sees them all. This is the behavioural test, not the
    # catalogue flag.
    witness=$(q "$ADMIN" "
        SELECT relname FROM (
          SELECT c.relname,
                 (xpath('/row/c/text()', query_to_xml(
                    format('SELECT count(*) AS c FROM %I.%I', n.nspname, c.relname),
                    false, true, '')))[1]::text::bigint AS cnt
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE n.nspname='public' AND c.relkind='r' AND c.relforcerowsecurity) t
        WHERE cnt > 0 ORDER BY cnt DESC LIMIT 1")
    if [ -z "$witness" ]; then
        die "every FORCE-RLS table is empty, so nothing can be proved. Load the data first (README step 6 of the migration sequence), then re-run."
    fi
    truth=$(q "$ADMIN" "SELECT count(*) FROM \"$witness\"")
    seen=$(q "$BACKUP" "SELECT count(*) FROM \"$witness\"")
    say "     witness table: $witness ($truth rows, no tenant scope set)"
    if [ "$seen" = "$truth" ] && [ "$truth" -gt 0 ]; then
        ok "ramos_backup sees all $seen rows -- BYPASSRLS is effective"
    else
        bad "ramos_backup sees $seen of $truth rows -- the attribute is set but not effective"
        VERDICT=no
    fi
fi

# ------------------------------------------- 5. a real dump, with real rows in it
if [ "${VERDICT:-}" != "no" ]; then
    say ""
    say "[5] A real pg_dump, and proof that protected rows are in it"
    tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
    if ! pg_dump "$BACKUP" --format=custom --no-owner --no-privileges \
            --file="$tmp/verify.dump" 2>"$tmp/err"; then
        bad "pg_dump failed"
        say "     $(head -3 "$tmp/err")"
        grep -q "row-level security" "$tmp/err" && say "     (the RLS refusal -- BYPASSRLS is not in effect for the dump)"
        VERDICT=no
    else
        rows=$(pg_restore --data-only --table="$witness" -f - "$tmp/verify.dump" 2>/dev/null \
            | awk '/^COPY /{i=1;next} /^\\\.$/{i=0} i{n++} END{print n+0}')
        say "     rows of $witness inside the archive: $rows (live: $truth)"
        if [ "$rows" -gt 0 ] && [ "$rows" -ge $(( truth * 9 / 10 )) ]; then
            ok "the dump provably contains protected rows"
        else
            bad "the archive has $rows rows of a table that holds $truth -- the dump is empty or partial"
            VERDICT=no
        fi
    fi
fi

# ---------------------------------------------------------------- 6. the verdict
say ""
say "======================================================================="
if [ "${VERDICT:-yes}" = "yes" ]; then
    say "${c_ok}N2 = YES.${c_off} ramos_backup can obtain BYPASSRLS and a dump taken with it"
    say "provably contains protected rows."
    say ""
    say "  -> Use the reviewed logical-backup architecture:"
    say "     deploy/aws/backup-logical.sh, scheduled per README step 12."
    say "  -> RDS snapshots and PITR remain the PRIMARY backup regardless."
    exit 0
fi

say "${c_warn}N2 = NO.${c_off} This instance will not give ramos_backup an effective BYPASSRLS."
say ""
say "This is a supported outcome, not a failure, and it changes only the"
say "SECONDARY backup. Do NOT work around it:"
say ""
say "  - do NOT weaken FORCE ROW LEVEL SECURITY"
say "  - do NOT grant BYPASSRLS to ramos_app or dump as it"
say "  - do NOT pass --enable-row-security (it exits zero having dumped nothing)"
say ""
say "  -> PRIMARY backup is unaffected. RDS automated snapshots and"
say "     point-in-time recovery operate below the SQL layer, where row-level"
say "     security has no jurisdiction. They are already enabled by"
say "     infrastructure.yaml with 14-day retention."
say ""
say "  -> FALLBACK for the portable copy -- snapshot export to S3, which is"
say "     also storage-level and equally RLS-irrelevant:"
say ""
say "     aws rds start-export-task \\"
say "       --export-task-identifier ramos-\$(date -u +%Y%m%d) \\"
say "       --source-arn <the ARN of an automated snapshot> \\"
say "       --s3-bucket-name <BackupBucketName> \\"
say "       --iam-role-arn <a role RDS may assume to write that bucket> \\"
say "       --kms-key-id <the stack's KMS key>"
say ""
say "     It writes Parquet rather than a pg_dump archive, so it restores into"
say "     analytics tooling rather than straight into Postgres. That is the"
say "     real cost of this branch, and it is worth stating plainly."
say ""
say "  -> Then disable the nightly timer so it does not fail every night:"
say "     sudo systemctl disable --now ramos-backup.timer"
exit 2
