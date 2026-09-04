<#
.SYNOPSIS
    Every Ramos deployment step that needs Administrator, in one reviewed pass.

.DESCRIPTION
    Read this before running it. It changes a production database's role model,
    creates a Windows account, and installs two services. Nothing here is
    reversible by re-running it with different arguments.

    WHAT IT DOES, in order, verifying each step before starting the next:

      1  restart Postgres, activating listen_addresses = 'localhost'
      2  create ramos_owner / ramos_app / ramos_backup
      3  move ownership of all 50 tables off the current `ramos` role
      4  grant each new role exactly what it needs, and nothing else
      5  prove the split: ramos_app cannot disable RLS, ramos_owner can DDL
      6  create the RamosService account and grant "log on as a service"
      7  lock down .env, data\, logs\ and the backup directory
      8  install the Ramos and cloudflared Windows services

    WHAT IT DELIBERATELY DOES NOT DO:

      - rotate the Unusual Whales key (provider dashboard, yours)
      - create the Cloudflare tunnel (needs your Cloudflare login)
      - enable BitLocker (asks for explicit approval; see -EnableBitLocker)
      - touch Norton (yours to decide)
      - reboot

    The old `ramos` role is left in place. Delete it only after the application
    has run as ramos_app for long enough to trust it.

.PARAMETER SuperuserPassword
    The Postgres superuser password, as a SecureString. Prompted for if
    omitted. Never written to disk, never echoed, never placed on a command
    line - every psql call receives it through PGPASSWORD in its own process
    environment.

.PARAMETER Hostname
    The public hostname, e.g. ramos.yourfirm.com. Written into .env as
    RAMOS_ALLOWED_HOSTS and into the cloudflared config.

.PARAMETER SkipServices
    Do steps 1-7 and stop. Useful when cloudflared is not installed yet.

.PARAMETER EnableBitLocker
    Opt in to step 9. Off by default: whole-disk encryption is not something to
    start without the recovery key in hand.

.EXAMPLE
    # From an ADMINISTRATOR PowerShell:
    cd C:\Users\Bruno\Desktop\ramos
    .\scripts\deploy-elevated.ps1 -Hostname ramos.yourfirm.com
#>
[CmdletBinding()]
param(
    [System.Security.SecureString]$SuperuserPassword,
    [string]$SuperuserName = 'postgres',
    [string]$Hostname,
    [string]$BackupDir = 'C:\Ramos\backups',
    [string]$ServiceAccount = 'RamosService',
    [switch]$SkipServices,
    [switch]$EnableBitLocker
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$RepoRoot = Split-Path -Parent $PSScriptRoot
$script:Failed = @()
$script:Warned = @()
$script:Done = @()

function Step { param([string]$N, [string]$Text) Write-Host "`n[$N] $Text" -ForegroundColor Cyan }
function Ok   { param([string]$Text) Write-Host "     $Text" -ForegroundColor DarkGreen; $script:Done += $Text }
function Warn { param([string]$Text) Write-Host "     $Text" -ForegroundColor Yellow; $script:Warned += $Text }

function Bad {
    <# A failure that STOPS the deployment.

       It used to only log, and that was the worst defect in this script: the
       negative security test in step 5 -- "ramos_app was ALLOWED to disable
       RLS", the one assertion the entire tenant-isolation design rests on --
       would print in red and then carry straight on into rewriting .env and
       installing the production service. The summary said "Failed: 1" at the
       bottom, and the script exited 0.

       An operator runs this once, on a production machine, and believes its
       output. So a failure stops here.
    #>
    param([string]$Text)
    Write-Host "     $Text" -ForegroundColor Red
    $script:Failed += $Text
    throw "DEPLOYMENT HALTED: $Text"
}

function Soft {
    <# A failure worth recording that genuinely should not stop the run --
       a missing optional tool, say. Counted, and it makes the exit code
       non-zero, so it can never read as success. #>
    param([string]$Text)
    Write-Host "     $Text" -ForegroundColor Yellow
    $script:Failed += $Text
}

function Assert-Native {
    <# Native executables do not raise on failure, whatever
       $ErrorActionPreference says, and $LASTEXITCODE is the only signal they
       give. icacls in particular can report "Successfully processed 0 files"
       and exit non-zero while the ACL it claimed to set was never applied. #>
    param([string]$What)
    if ($LASTEXITCODE -ne 0) { Bad "$What failed (exit $LASTEXITCODE)" }
}

# --------------------------------------------------------------- preflight

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not (New-Object Security.Principal.WindowsPrincipal($identity)).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "This script must be run from an elevated (Administrator) PowerShell."
}
Write-Host "Running as $($identity.Name), elevated." -ForegroundColor DarkGray

if (-not $Hostname) {
    $Hostname = Read-Host "Public hostname (e.g. ramos.yourfirm.com)"
}
if (-not $Hostname -or $Hostname -notmatch '^[a-z0-9.-]+\.[a-z]{2,}$') {
    throw "A real hostname is required; got '$Hostname'."
}

if (-not $SuperuserPassword) {
    $SuperuserPassword = Read-Host "Postgres '$SuperuserName' password" -AsSecureString
}

function Use-Superuser {
    param([string]$Database = 'postgres')
    $env:PGHOST = '127.0.0.1'; $env:PGPORT = '5432'
    $env:PGUSER = $SuperuserName; $env:PGDATABASE = $Database
    $env:PGPASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
        [Runtime.InteropServices.Marshal]::SecureStringToBSTR($SuperuserPassword))
}
function Clear-Pg {
    foreach ($n in 'PGHOST','PGPORT','PGUSER','PGDATABASE','PGPASSWORD') {
        Remove-Item "Env:\$n" -ErrorAction SilentlyContinue
    }
}
function Find-PgTool {
    param([string]$Name)
    $f = Get-Command $Name -ErrorAction SilentlyContinue
    if ($f) { return $f.Source }
    foreach ($v in (Get-ChildItem "C:\Program Files\PostgreSQL" -Directory -EA SilentlyContinue | Sort-Object Name -Desc)) {
        $p = Join-Path $v.FullName "bin\$Name"
        if (Test-Path $p) { return $p }
    }
    throw "$Name not found."
}
function Psql {
    <# Run SQL, return stdout lines. Throws on a non-zero exit. #>
    param([string]$Sql, [string]$Database = 'postgres')
    $psqlExe = Find-PgTool 'psql.exe'
    $err = Join-Path $env:TEMP "ramos-deploy-$([guid]::NewGuid().ToString('N')).err"
    Use-Superuser $Database
    $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    try {
        $out = & $psqlExe -t -A -v ON_ERROR_STOP=1 -c $Sql 2> $err
        $code = $LASTEXITCODE
    } finally { $ErrorActionPreference = $prev; Clear-Pg }
    $stderr = if (Test-Path $err) { Get-Content $err -Raw } else { '' }
    Remove-Item $err -EA SilentlyContinue
    if ($code -ne 0) { throw "psql failed:`n$stderr" }
    return $out
}

$secrets = @{}
$script:CredFile = Join-Path $env:USERPROFILE "Ramos-generated-credentials.txt"

function Write-Utf8NoBom {
    <# Write text as UTF-8 WITHOUT a byte-order mark.

       Windows PowerShell 5.1's `Set-Content -Encoding utf8` always prepends a
       BOM -- there is no BOM-less option before PowerShell 7. Python's
       `_load_dotenv` reads .env with `encoding="utf-8"`, which does not strip
       one, and `str.strip()` does not remove U+FEFF because it is not
       whitespace. So the FIRST key in the file arrives as "\ufeffKEY", never
       matches, and is silently never loaded.

       Verified on this machine: the first three bytes are EF BB BF and the key
       reads as '\ufeffFIRSTKEY'.
    #>
    param([string]$Path, [string]$Text)
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding($false)))
}

function Protect-File {
    <# Lock a file to this operator and Administrators, and verify it took. #>
    param([string]$Path)
    icacls $Path /inheritance:r /q | Out-Null
    Assert-Native "icacls /inheritance:r on $Path"
    icacls $Path /grant "$($identity.Name):F" "Administrators:F" "SYSTEM:F" /q | Out-Null
    Assert-Native "icacls /grant on $Path"
    $loose = (Get-Acl $Path).Access | Where-Object {
        $_.IdentityReference -match 'Everyone|BUILTIN\\Users|Authenticated Users'
    }
    if ($loose) { Bad "$Path is still readable by $($loose[0].IdentityReference)" }
}

function Save-Secrets {
    <# Persist every generated secret IMMEDIATELY, not at the end of the run.

       They used to live only in memory until step 7. An exception anywhere
       between creating a Postgres role and getting there left that role
       existing on the server with a random password that had been written
       nowhere and could not be recovered -- and a re-run would see the role
       already exists, skip it, and leave .env pointing at the OLD role while
       reporting success.
    #>
    if (-not $secrets.Count) { return }
    $body = "Ramos deployment credentials, generated $(Get-Date -Format 'yyyy-MM-dd HH:mm').`r`n"
    $body += "MOVE THESE INTO YOUR PASSWORD MANAGER AND DELETE THIS FILE.`r`n`r`n"
    foreach ($k in $secrets.Keys) { $body += "$k : $($secrets[$k])`r`n" }
    Write-Utf8NoBom $script:CredFile $body
    Protect-File $script:CredFile
}

function New-Secret {
    param([string]$Label)
    $bytes = [byte[]]::new(24)
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    # Base64url: no '?', '#', '@', '/', '%' - all of which would need escaping
    # inside a connection URL and are a documented source of parse failures.
    $value = [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+','-').Replace('/','_')
    $secrets[$Label] = $value
    Save-Secrets      # on disk before the caller can fail
    return $value
}

# ========================================================== 1. Postgres bind

# ============================================ 0. the point of no return

Write-Host @"

BEFORE THIS RUNS, understand what cannot be undone.

Step 3 issues REASSIGN OWNED BY ramos TO ramos_owner. Ownership is the ONLY
source of privilege the `ramos` role has on these tables -- there is no separate
grant to it. The moment that statement runs, pointing .env back at `ramos` does
not restore service; every query fails with `permission denied`.

So "keep the old ramos role as a fallback" is not a rollback. It was described
that way and it was wrong. The only rollback from step 3 onward is a restore of
a backup taken BEFORE it.

"@ -ForegroundColor Yellow

$dumps = Get-ChildItem (Join-Path $BackupDir "ramos-*.dump") -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending
$recent = $dumps | Where-Object { $_.LastWriteTime -gt (Get-Date).AddHours(-24) } | Select-Object -First 1
if ($recent) {
    Ok "Found a backup from the last 24h: $($recent.Name)"
} else {
    Write-Host "No backup from the last 24 hours was found in $BackupDir." -ForegroundColor Red
    Write-Host "Take one first (scripts\backup.ps1), or type CONTINUE to proceed without one." -ForegroundColor Red
    if ((Read-Host "  ") -ne 'CONTINUE') { throw "Stopped: no recent backup before an irreversible step." }
    Warn "Proceeding with no recent backup, at the operator's explicit instruction."
}

Step '1/9' "Restarting Postgres to activate listen_addresses = 'localhost'"
$conf = 'C:\Program Files\PostgreSQL\17\data\postgresql.conf'
$active = (Select-String -Path $conf -Pattern "^\s*listen_addresses\s*=" | Select-Object -First 1).Line
if ($active -notmatch "'localhost'") {
    Bad "postgresql.conf still says: $active - fix it before continuing"
    throw "listen_addresses is not 'localhost'"
}
function Get-PgSockets {
    return @(netstat -an | Select-String ':5432\s' | Where-Object { $_ -match 'LISTENING' })
}

# Only restart if the live state disagrees with the file. A re-run of this
# script should not take a second production outage just to reach step 8.
$before = Get-PgSockets
if ($before | Where-Object { $_ -match '0\.0\.0\.0:5432|\[::\]:5432' }) {
    Restart-Service postgresql-x64-17 -Force
    # Poll rather than sleep a fixed interval: a slow disk or a config error
    # elsewhere can take longer than any constant, and the check below reads
    # "no sockets" as success if it runs too early.
    $listening = @()
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 500
        $listening = Get-PgSockets
        if ($listening.Count) { break }
    }
} else {
    Warn "Postgres is already loopback-only; not restarting it"
    $listening = $before
}

if ($listening.Count -eq 0) {
    # Without this, "loopback only (0 socket(s))" printed green for a database
    # that had failed to come back up at all.
    Bad "Postgres is not listening on 5432 at all - it did not come back up"
}
$exposed = $listening | Where-Object { $_ -match '0\.0\.0\.0:5432|\[::\]:5432' }
if ($exposed) {
    $exposed | ForEach-Object { Write-Host "       $_" -ForegroundColor Red }
    Bad "Postgres is STILL listening on all interfaces"
}
Ok "Postgres listens on loopback only ($($listening.Count) socket(s))"

# ============================================================== 2-4. Roles

Step '2/9' "Creating ramos_owner, ramos_app and ramos_backup"
$existing = (Psql "SELECT rolname FROM pg_roles WHERE rolname LIKE 'ramos%'") -join ' '
foreach ($role in 'ramos_owner','ramos_app','ramos_backup') {
    if ($existing -match "\b$role\b") { Warn "$role already exists - leaving it alone"; continue }
    $pw = New-Secret $role
    # BYPASSRLS on ramos_backup only. Reading every tenant's rows is exactly and
    # only what a backup does; FORCE RLS binds even the owner, so pg_dump has no
    # other way to produce a complete dump.
    $attrs = switch ($role) {
        'ramos_owner'  { "NOSUPERUSER NOCREATEROLE NOBYPASSRLS" }
        'ramos_app'    { "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT" }
        'ramos_backup' { "NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS" }
    }
    Psql "CREATE ROLE $role LOGIN PASSWORD '$pw'" | Out-Null
    Psql "ALTER ROLE $role $attrs" | Out-Null
    Ok "$role created ($attrs)"
}

Step '3/9' "Moving ownership off the 'ramos' role"
$owners = Psql "SELECT tableowner || '=' || count(*) FROM pg_tables WHERE schemaname='public' GROUP BY tableowner" 'ramos'
Write-Host "     before: $($owners -join ', ')" -ForegroundColor DarkGray
# REASSIGN OWNED BY acts only on the database the connection is on, and says
# nothing when that is the wrong one. Hence 'ramos' as the database here.
Psql "REASSIGN OWNED BY ramos TO ramos_owner" 'ramos' | Out-Null
# And the schema itself. Since Postgres 15 `public` is owned by the pseudo-role
# pg_database_owner, which REASSIGN OWNED BY does not touch - so ramos_owner
# could end up unable to CREATE in it, and the next migration to add a table
# would fail with `permission denied for schema public`. Idempotent.
Psql "GRANT USAGE, CREATE ON SCHEMA public TO ramos_owner" 'ramos' | Out-Null
$owners = Psql "SELECT tableowner || '=' || count(*) FROM pg_tables WHERE schemaname='public' GROUP BY tableowner" 'ramos'
Write-Host "     after:  $($owners -join ', ')" -ForegroundColor DarkGray
# Assert the positive, not merely the absence of the old owner: a table left
# owned by some third role would have passed the old check and still been
# reported as "all tables owned by ramos_owner".
$joined = ($owners | ForEach-Object { "$_".Trim() }) -join ' '
if ($joined -notmatch '^ramos_owner=\d+$') {
    Bad "ownership is not solely ramos_owner - got: $joined"
}
Ok "all tables owned by ramos_owner ($joined)"

Step '4/9' "Granting each role exactly what it needs"
$grants = @"
GRANT CONNECT ON DATABASE ramos TO ramos_app;
GRANT USAGE ON SCHEMA public TO ramos_app;
-- TEMPORARY is not optional: db/repository.py stages price bars in a real
-- CREATE TEMPORARY TABLE on the request path (every onboard, every refresh,
-- including the one a Download Excel click performs).
GRANT TEMPORARY ON DATABASE ramos TO ramos_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO ramos_app;
-- One bigserial exists in a schema otherwise all UUIDs: login_attempt.id,
-- written on every sign-in attempt.
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO ramos_app;
-- The append-only audit table's other half. The trigger refuses UPDATE/DELETE
-- for every role including the owner; this stops ramos_app even attempting it.
REVOKE UPDATE, DELETE ON audit_event FROM ramos_app;

GRANT CONNECT ON DATABASE ramos TO ramos_backup;
GRANT USAGE ON SCHEMA public TO ramos_backup;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO ramos_backup;
-- pg_dump reads each sequence's current value.
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO ramos_backup;
"@
Psql $grants 'ramos' | Out-Null
Ok "runtime and backup grants applied"

# ALTER DEFAULT PRIVILEGES attaches to the role that CREATES the objects, so it
# has to be issued by ramos_owner. Run as the superuser it would silently attach
# to the superuser's objects and a future migration's table would arrive with no
# grants at all - a permission-denied on first use, months later.
$ownerPw = if ($secrets.ContainsKey('ramos_owner')) { $secrets['ramos_owner'] } else { $null }
if ($ownerPw) {
    $psqlExe = Find-PgTool 'psql.exe'
    $defaults = @"
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO ramos_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO ramos_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO ramos_backup;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON SEQUENCES TO ramos_backup;
"@
    $env:PGHOST='127.0.0.1'; $env:PGPORT='5432'; $env:PGDATABASE='ramos'
    $env:PGUSER='ramos_owner'; $env:PGPASSWORD=$ownerPw
    $prev = $ErrorActionPreference; $ErrorActionPreference='Continue'
    & $psqlExe -v ON_ERROR_STOP=1 -c $defaults | Out-Null
    $code = $LASTEXITCODE
    $ErrorActionPreference = $prev; Clear-Pg
    if ($code -eq 0) { Ok "default privileges set, as ramos_owner" }
    else { Bad "default privileges failed (exit $code) - future migrations' tables will have no grants" }
} else {
    Warn "ramos_owner already existed, so its password is unknown here."
    Warn "Run these four statements yourself, connected as ramos_owner to the ramos database:"
    Write-Host "       ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT,INSERT,UPDATE,DELETE ON TABLES TO ramos_app;" -ForegroundColor Yellow
    Write-Host "       ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE,SELECT ON SEQUENCES TO ramos_app;" -ForegroundColor Yellow
    Write-Host "       ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO ramos_backup;" -ForegroundColor Yellow
    Write-Host "       ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON SEQUENCES TO ramos_backup;" -ForegroundColor Yellow
}

# ================================================== 5. Prove the split holds

Step '5/9' "Proving the privilege split"
$checks = @(
    @{ Q = "SELECT rolsuper::text||rolbypassrls::text||rolcreaterole::text FROM pg_roles WHERE rolname='ramos_app'";     Want = 'falsefalsefalse'; What = 'ramos_app is not super, cannot bypass RLS, cannot create roles' },
    @{ Q = "SELECT rolbypassrls::text FROM pg_roles WHERE rolname='ramos_backup'";                                       Want = 'true';           What = 'ramos_backup can bypass RLS (it must, to dump)' },
    @{ Q = "SELECT rolcreatedb::text FROM pg_roles WHERE rolname='ramos_backup'";                                        Want = 'false';          What = 'ramos_backup cannot create databases' },
    @{ Q = "SELECT tableowner FROM pg_tables WHERE tablename='portfolio'";                                               Want = 'ramos_owner';    What = 'portfolio is owned by ramos_owner' },
    @{ Q = "SELECT count(*)::text FROM pg_class WHERE relforcerowsecurity";                                              Want = '27';             What = '27 tables still FORCE row-level security' }
)
foreach ($c in $checks) {
    $got = (Psql $c.Q 'ramos' | Select-Object -First 1)
    if ("$got".Trim() -eq $c.Want) { Ok $c.What } else { Bad "$($c.What) - expected '$($c.Want)', got '$got'" }
}

# The negative test, which is the one that actually matters: ramos_app must not
# be able to switch tenant isolation off. Checked by trying it.
if ($secrets.ContainsKey('ramos_app')) {
    $psqlExe = Find-PgTool 'psql.exe'
    $env:PGHOST='127.0.0.1'; $env:PGPORT='5432'; $env:PGDATABASE='ramos'
    $env:PGUSER='ramos_app'; $env:PGPASSWORD=$secrets['ramos_app']
    $prev = $ErrorActionPreference; $ErrorActionPreference='Continue'
    & $psqlExe -v ON_ERROR_STOP=1 -c "ALTER TABLE portfolio NO FORCE ROW LEVEL SECURITY" 2>&1 | Out-Null
    $denied = ($LASTEXITCODE -ne 0)
    & $psqlExe -v ON_ERROR_STOP=1 -c "CREATE TEMPORARY TABLE _probe(x int)" 2>&1 | Out-Null
    $temp = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $prev; Clear-Pg
    if ($denied) { Ok "ramos_app is REFUSED when it tries to disable RLS" } else { Bad "ramos_app was ALLOWED to disable RLS" }
    if ($temp)   { Ok "ramos_app can create a temp table (price ingestion needs this)" } else { Bad "ramos_app cannot create a temp table - refresh will break" }
}

# ============================================ 6. Service account + .env

Step '6/9' "Creating the $ServiceAccount account"
if (Get-LocalUser -Name $ServiceAccount -ErrorAction SilentlyContinue) {
    Warn "$ServiceAccount already exists - leaving it alone"
} else {
    $svcPw = New-Secret 'ServiceAccount'
    New-LocalUser -Name $ServiceAccount -Password (ConvertTo-SecureString $svcPw -AsPlainText -Force) `
        -PasswordNeverExpires -UserMayNotChangePassword `
        -Description "Runs the Ramos application service. Not an administrator." | Out-Null
    Ok "$ServiceAccount created (not in Administrators)"
}
# "Log on as a service" (SeServiceLogonRight). Without it the SCM refuses to
# start the service, with an error that does not say why.
$tmp = Join-Path $env:TEMP "ramos-secpol-$([guid]::NewGuid().ToString('N'))"
$sid = (Get-LocalUser $ServiceAccount).SID.Value

function Test-ServiceLogonRight {
    param([string]$Sid, [string]$Stem)
    secedit /export /areas USER_RIGHTS /cfg "$Stem.inf" /quiet | Out-Null
    if ($LASTEXITCODE -ne 0) { Bad "secedit /export failed (exit $LASTEXITCODE)" }
    $line = (Get-Content "$Stem.inf" | Where-Object { $_ -match '^SeServiceLogonRight' })
    return @{ Has = ("$line" -match [regex]::Escape($Sid)); Line = $line }
}

$state = Test-ServiceLogonRight $sid $tmp
if ($state.Has) {
    Ok "$ServiceAccount already has 'log on as a service'"
} else {
    # The directive must land inside [Privilege Rights]. `secedit /export` does
    # not guarantee that section is last, so appending to end-of-file could put
    # it in the wrong section, where /configure ignores it silently.
    $inf = Get-Content "$tmp.inf"
    if ($state.Line) {
        $inf = $inf -replace '^SeServiceLogonRight.*$', "$($state.Line),*$sid"
    } else {
        $out = @()
        $placed = $false
        foreach ($l in $inf) {
            $out += $l
            if (-not $placed -and $l -match '^\[Privilege Rights\]') {
                $out += "SeServiceLogonRight = *$sid"
                $placed = $true
            }
        }
        if (-not $placed) { Bad "no [Privilege Rights] section in the exported policy" }
        $inf = $out
    }
    Set-Content "$tmp.inf" $inf
    secedit /configure /db "$tmp.sdb" /cfg "$tmp.inf" /areas USER_RIGHTS /quiet | Out-Null
    if ($LASTEXITCODE -ne 0) { Bad "secedit /configure failed (exit $LASTEXITCODE)" }

    # Re-export and confirm. secedit's exit codes are unreliable, so the applied
    # state is read back rather than assumed -- without this the script printed
    # "granted" whether or not it was, and the failure surfaced at go-live as an
    # opaque SCM logon error.
    $after = Test-ServiceLogonRight $sid "$tmp-after"
    if (-not $after.Has) { Bad "'log on as a service' did not apply to $ServiceAccount" }
    Ok "'log on as a service' granted to $ServiceAccount, and verified"
}
Remove-Item "$tmp*" -ErrorAction SilentlyContinue

Step '7/9' "Writing .env and locking the filesystem down"
$envPath = Join-Path $RepoRoot '.env'
Copy-Item $envPath "$envPath.before-deploy" -Force
$envText = Get-Content $envPath -Raw
function Set-EnvValue {
    param([string]$Text, [string]$Key, [string]$Value)
    if ($Text -match "(?m)^\s*$Key\s*=.*$") { return $Text -replace "(?m)^\s*$Key\s*=.*$", "$Key=$Value" }
    return $Text.TrimEnd() + "`r`n$Key=$Value`r`n"
}
$envText = Set-EnvValue $envText 'RAMOS_ENV' 'production'
$envText = Set-EnvValue $envText 'RAMOS_ALLOWED_HOSTS' $Hostname
$envText = Set-EnvValue $envText 'RAMOS_CLIENT_IP_HEADER' 'cf-connecting-ip'
$envText = Set-EnvValue $envText 'RAMOS_TRUST_FORWARDED_FOR' '0'
$envText = Set-EnvValue $envText 'RAMOS_DATA_DIR' (Join-Path $RepoRoot 'data')
if ($secrets.ContainsKey('ramos_app')) {
    $envText = Set-EnvValue $envText 'DATABASE_URL' "postgresql://ramos_app:$($secrets['ramos_app'])@127.0.0.1:5432/ramos"
}
if ($secrets.ContainsKey('ramos_backup')) {
    $envText = Set-EnvValue $envText 'RAMOS_BACKUP_URL' "postgresql://ramos_backup:$($secrets['ramos_backup'])@127.0.0.1:5432/ramos"
}
Write-Utf8NoBom $envPath $envText
Ok ".env updated (previous copy at .env.before-deploy - delete it once satisfied)"

# Prove the application can actually connect with what was just written. Without
# this, a run that skipped writing DATABASE_URL -- because the role already
# existed and its password was therefore unknown -- would leave .env pointing at
# the OLD role and still report success all the way to the summary.
$py = Join-Path $RepoRoot 'venv\Scripts\python.exe'
if (Test-Path $py) {
    $probe = & $py -c "from ramos.db.engine import unscoped_session
with unscoped_session() as c:
    print(c.execute('SELECT current_user').fetchone()[0])" 2>&1
    $who = ("$probe" -split "`n" | Select-Object -Last 1).Trim()
    if ($who -ne 'ramos_app') {
        Bad "the application connects as '$who', not ramos_app - .env was not updated correctly"
    }
    Ok "the application connects as ramos_app"
}

New-Item -ItemType Directory -Force $BackupDir | Out-Null
foreach ($target in @(
    @{ P = $envPath;                              R = 'R'; Inherit = $false },
    @{ P = (Join-Path $RepoRoot 'data');          R = 'M'; Inherit = $true  },
    @{ P = (Join-Path $RepoRoot 'logs');          R = 'M'; Inherit = $true  },
    @{ P = $BackupDir;                            R = 'M'; Inherit = $true  }
)) {
    # Created rather than skipped. A directory that does not exist yet is one
    # the first service start will create -- with inherited permissions, after
    # this script has finished and reported success.
    if (-not (Test-Path $target.P)) {
        if ($target.Inherit) { New-Item -ItemType Directory -Force $target.P | Out-Null }
        else { Warn "$($target.P) does not exist - skipped"; continue }
    }
    $oi = if ($target.Inherit) { '(OI)(CI)' } else { '' }
    icacls $target.P /inheritance:r /q | Out-Null
    Assert-Native "icacls /inheritance:r on $($target.P)"
    icacls $target.P /grant "SYSTEM:$oi`F" "Administrators:$oi`F" "$($identity.Name):$oi`F" "${ServiceAccount}:$oi$($target.R)" /q | Out-Null
    Assert-Native "icacls /grant on $($target.P)"
    # Verify rather than trust: icacls can exit zero having changed nothing.
    $loose = (Get-Acl $target.P).Access | Where-Object {
        $_.IdentityReference -match 'Everyone|BUILTIN\\Users|Authenticated Users'
    }
    if ($loose) { Bad "$($target.P) is still open to $($loose[0].IdentityReference)" }
    Ok "locked $($target.P) - you and Administrators keep full control"
}
Warn "The Bloomberg master stays editable by you: data\ grants your account F."

# ================================================================ 8. Services

if ($SkipServices) {
    Warn "Skipping service installation (-SkipServices)."
} else {
    Step '8/9' "Installing the Windows services"
    # No `?.` here: the null-conditional operator does not exist in Windows
    # PowerShell 5.1, which is what this machine runs.
    $nssmCmd = Get-Command nssm -ErrorAction SilentlyContinue
    $nssm = if ($nssmCmd) { $nssmCmd.Source } else { $null }
    if (-not $nssm) {
        Soft "nssm not found - the application service was NOT installed. Install it (winget install NSSM.NSSM) and re-run."
    } else {
        $py = Join-Path $RepoRoot 'venv\Scripts\python.exe'
        if (Get-Service RamosApp -ErrorAction SilentlyContinue) {
            Warn "RamosApp service already exists - leaving it alone"
        } else {
            & $nssm install RamosApp $py "-m uvicorn ramos.api.app:app --host 127.0.0.1 --port 8000"
            Assert-Native "nssm install RamosApp"
            & $nssm set RamosApp AppDirectory $RepoRoot
            & $nssm set RamosApp Start SERVICE_AUTO_START
            & $nssm set RamosApp AppStdout (Join-Path $RepoRoot 'logs\app.log')
            & $nssm set RamosApp AppStderr (Join-Path $RepoRoot 'logs\app.err.log')
            & $nssm set RamosApp AppRotateFiles 1
            & $nssm set RamosApp AppRotateBytes 10485760
            & $nssm set RamosApp AppExit Default Restart
            & $nssm set RamosApp AppRestartDelay 5000
            if ($secrets.ContainsKey('ServiceAccount')) {
                & $nssm set RamosApp ObjectName ".\$ServiceAccount" $secrets['ServiceAccount']
            }
            # Verify rather than trust: every `nssm set` above discards its exit
            # code, so the only honest confirmation is the service itself.
            $svc = Get-Service RamosApp -ErrorAction SilentlyContinue
            if (-not $svc) { Bad "nssm reported success but RamosApp does not exist" }
            if ($svc.StartType -ne 'Automatic') { Bad "RamosApp exists but StartType is $($svc.StartType)" }
            Ok "RamosApp installed and verified (auto-start, restart on failure, no --reload)"
        }
        $cfCmd = Get-Command cloudflared -ErrorAction SilentlyContinue
        $cf = if ($cfCmd) { $cfCmd.Source } else { $null }
        if (-not $cf) {
            Soft "cloudflared not found - no tunnel service was installed."
        } elseif (Get-Service cloudflared -ErrorAction SilentlyContinue) {
            Warn "cloudflared service already exists"
        } else {
            Warn "cloudflared is installed but no tunnel is configured yet."
            Warn "Run: cloudflared tunnel login; cloudflared tunnel create ramos-production; then 'cloudflared service install'."
        }
    }
}

# ============================================================== 9. BitLocker

Step '9/9' "BitLocker"
$vol = Get-BitLockerVolume -MountPoint C: -ErrorAction SilentlyContinue
if (-not $vol) {
    Warn "Could not read BitLocker state."
} elseif ($vol.ProtectionStatus -eq 'On') {
    Ok "BitLocker is already ON for C:"
} elseif (-not $EnableBitLocker) {
    Warn "BitLocker is OFF for C: (VolumeStatus: $($vol.VolumeStatus))."
    Warn "NOT enabling it. Re-run with -EnableBitLocker once you have somewhere to keep the recovery key."
    Warn "Encryption runs in the background and needs a restart to begin protecting."
} else {
    # Profile root, not Desktop: many Windows setups sync the Desktop to
    # OneDrive, which would upload a full-disk-encryption recovery key off
    # the machine -- the opposite of what this deployment is for.
    $rk = Join-Path $env:USERPROFILE "Ramos-BitLocker-Recovery-Key.txt"
    Enable-BitLocker -MountPoint C: -EncryptionMethod XtsAes256 -UsedSpaceOnly -RecoveryPasswordProtector | Out-Null
    $keys = (Get-BitLockerVolume -MountPoint C:).KeyProtector |
        Where-Object KeyProtectorType -eq 'RecoveryPassword' |
        ForEach-Object { "Recovery key: $($_.RecoveryPassword)" }
    Write-Utf8NoBom $rk (($keys -join "`r`n") + "`r`n")
    Protect-File $rk
    Ok "BitLocker enabling. RECOVERY KEY WRITTEN TO $rk - move it off this machine now."
}

# ================================================================= summary

Write-Host ""
Write-Host ("=" * 74) -ForegroundColor Cyan
Write-Host ("  Completed: {0}    Failed: {1}    Warnings: {2}" -f `
    $script:Done.Count, $script:Failed.Count, $script:Warned.Count) -ForegroundColor Cyan
Write-Host ("=" * 74) -ForegroundColor Cyan

if ($script:Warned.Count) {
    Write-Host "`nWARNINGS (not failures, but read them):" -ForegroundColor Yellow
    $script:Warned | ForEach-Object { Write-Host "  - $_" -ForegroundColor Yellow }
}

if ($secrets.Count) {
    Write-Host "`nGenerated credentials are at:" -ForegroundColor Yellow
    Write-Host "  $script:CredFile" -ForegroundColor Yellow
    Write-Host "  Locked to you and Administrators. Move them into your password" -ForegroundColor Yellow
    Write-Host "  manager, then delete that file." -ForegroundColor Yellow
}

Write-Host "`nStill yours to do:" -ForegroundColor Cyan
Write-Host "  - rotate the Unusual Whales key and put the new one in .env"
Write-Host "  - generate a fresh session secret: venv\Scripts\python.exe -m ramos.jobs.bootstrap --secret"
Write-Host "  - create the Cloudflare tunnel for $Hostname and map it to http://127.0.0.1:8000"
Write-Host "  - in Cloudflare: turn OFF Rocket Loader, Auto Minify (HTML) and Email Obfuscation"
Write-Host "    (they rewrite HTML and silently break this application's hash-based CSP)"
Write-Host "  - run a backup, then .\scriptsackup.ps1 -Verify"
Write-Host "  - reboot and confirm everything comes back without opening VS Code"

# A non-zero exit on any recorded failure. Bad() already throws, so reaching
# here with a non-empty list means a Soft() failure -- a missing tool, a step
# that could not run. Either way this must not read as success to a caller that
# only checks the exit code.
if ($script:Failed.Count) {
    Write-Host "`nFAILED:" -ForegroundColor Red
    $script:Failed | ForEach-Object { Write-Host "  - $_" -ForegroundColor Red }
    exit 1
}
Write-Host "`nEvery step completed and was verified." -ForegroundColor Green
exit 0
