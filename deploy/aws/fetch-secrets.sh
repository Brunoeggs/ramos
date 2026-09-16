#!/usr/bin/env bash
#
# Fetch Ramos's secrets from SSM Parameter Store into a systemd EnvironmentFile.
#
# Run by ramos-secrets.service, which is ordered strictly before ramos.service.
# See that unit for why it is a separate unit rather than an ExecStartPre.
#
# WHY PARAMETER STORE AND NOT SECRETS MANAGER.
#   Standard-tier SecureString parameters are free; Secrets Manager is $0.40 per
#   secret per month. Secrets Manager's advantage is managed rotation, and this
#   application reads its secrets exactly once, at process start -- it cannot
#   consume a rotated credential without a restart, so it would be paying for a
#   feature it cannot use. Both encrypt with KMS and both are IAM-scoped.
#   Revisit if automated RDS credential rotation is ever wanted.
#
# WHY NOT BAKE THEM INTO AN AMI OR A .env ON THE VOLUME.
#   An AMI is copyable and shareable; an EBS volume is snapshotted, and every
#   snapshot would then carry the session secret and the database password. /run
#   is tmpfs: these values exist in RAM, are readable only by the ramos user,
#   and are gone on reboot.
#
# NOTE ON `.env`. `ramos.config._load_dotenv` reads REPO_ROOT/.env if it exists,
# and only fills variables that are NOT already set -- the real environment
# always wins. A production deployment ships no .env at all; this file and
# /etc/ramos/production.env are the whole configuration.

set -euo pipefail

ENV_FILE="${RAMOS_ENV_FILE:-/run/ramos/env}"
PREFIX="${RAMOS_SSM_PREFIX:-/ramos/production}"

log() { printf '%s\n' "$*" >&2; }
die() { log "fetch-secrets: $*"; exit 1; }

command -v aws >/dev/null 2>&1 || die "the AWS CLI is not installed"

# --- region ----------------------------------------------------------------
# From IMDSv2. A token is required because the instance is configured with
# HttpTokens=required (IMDSv1 is the SSRF-reachable one: any request the
# application could be tricked into making would return credentials).
if [ -z "${AWS_REGION:-}" ]; then
    token=$(curl -fsS -X PUT "http://169.254.169.254/latest/api/token" \
        -H "X-aws-ec2-metadata-token-ttl-seconds: 60" --max-time 5) \
        || die "could not get an IMDSv2 token; is this an EC2 instance?"
    AWS_REGION=$(curl -fsS -H "X-aws-ec2-metadata-token: $token" \
        --max-time 5 "http://169.254.169.254/latest/meta-data/placement/region") \
        || die "could not read the instance region from IMDS"
    export AWS_REGION
fi

# --- the parameters --------------------------------------------------------
# Every one is required. A deployment missing any of them must fail here, with
# the name printed, rather than start and refuse its first request.
#
# DATABASE_URL is stored whole rather than assembled from an endpoint and a
# password. One parameter, one thing to rotate, and no chance of the two halves
# disagreeing. The cost is that rotating the database password means rewriting
# the URL -- acceptable at this scale, and written down here so it is a known
# trade rather than a discovery.
# THE ONE CHANGE THIS FILE NEEDED FOR MANDATORY MFA. `RAMOS_MFA_KEY` encrypts
# stored TOTP secrets; the application refuses to start without it, so it has to
# arrive by the same path as the session secret rather than by a second
# mechanism invented for it.
#
# Nothing else here changes: the same SSM prefix, the same `--with-decryption`,
# the same instance role, the same tmpfs destination at 0600. The instance role
# already allows `ssm:GetParameter` on `${PREFIX}/*`, so NO IAM CHANGE IS
# REQUIRED -- only the parameter itself, created once by an operator.
NAMES=(
    RAMOS_SESSION_SECRET
    DATABASE_URL
    UW_API_KEY
    RAMOS_MFA_KEY
)

umask 077
tmp=$(mktemp "${ENV_FILE}.XXXXXX")
trap 'rm -f "$tmp"' EXIT

for name in "${NAMES[@]}"; do
    value=$(aws ssm get-parameter \
        --name "${PREFIX}/${name}" \
        --with-decryption \
        --query 'Parameter.Value' \
        --output text 2>/dev/null) \
        || die "could not read ${PREFIX}/${name} -- does it exist, and does the instance role allow ssm:GetParameter on it?"

    [ -n "$value" ] && [ "$value" != "None" ] \
        || die "${PREFIX}/${name} is empty"

    # systemd's EnvironmentFile parser is not a shell. A value containing a
    # newline would silently become two entries, the second of which is
    # garbage -- and for DATABASE_URL that means a truncated password reaching
    # Postgres as a whole credential. Refuse it here rather than debug it there.
    case "$value" in
        *$'\n'*) die "${PREFIX}/${name} contains a newline; systemd cannot carry it" ;;
    esac

    printf '%s=%s\n' "$name" "$value" >> "$tmp"
done

# Atomic publish, same directory so the rename cannot cross a filesystem.
chmod 0600 "$tmp"
mv -f "$tmp" "$ENV_FILE"
trap - EXIT

log "fetch-secrets: wrote ${#NAMES[@]} values to ${ENV_FILE}"
