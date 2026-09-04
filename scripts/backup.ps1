<#
.SYNOPSIS
    Back up everything Ramos cannot regenerate, and prove the backup restores.

.DESCRIPTION
    Four things go in a backup here, and only the first is obvious:

      1. the database          - the only wholly irreplaceable thing
      2. the Bloomberg master  - an operator's manual refresh work
      3. the export template   - a Bloomberg workbook nobody can rebuild from
                                 source; 283 of its cells are BQL calls
      4. the migration history - so a restored database can be told what
                                 schema it is

    `.env` is deliberately NOT included. A backup that carries the session
    secret and the vendor key turns every copy of it into a credential store,
    and those copies live on a second disk with different permissions. Back it
    up once, by hand, to wherever you keep passwords.

    TWO CONNECTION STRINGS, and they are not interchangeable:

      RAMOS_BACKUP_URL   ramos_backup - SELECT-only, BYPASSRLS. Reads the data.
                         Twenty-seven tables carry FORCE ROW LEVEL SECURITY,
                         which binds the table's OWNER too, so no ordinary role
                         can dump this database at all.

      RAMOS_ADMIN_URL    a role with CREATEDB. Used ONLY by -Verify, and only
                         for CREATE DATABASE and DROP DATABASE on the scratch
                         database. Not needed for a plain backup.

    That second variable exists because of a defect this script shipped with:
    `ramos_backup` is deliberately NOCREATEDB, so it could not create the
    scratch database `-Verify` needs, and the verification the whole design
    rests on could never have run. Granting CREATEDB to the backup role would
    have been the smaller change and the wrong one - a role that reads every
    tenant's rows should not also be able to create databases.

.PARAMETER Verify
    Restore the newest dump into a scratch database, compare its row counts
    against the live database table by table, check the structure, then drop
    it. A backup is not valid because a file exists. Run it now, and quarterly.

.EXAMPLE
    $env:RAMOS_BACKUP_URL = "postgresql://ramos_backup:...@127.0.0.1:5432/ramos"
    .\scripts\backup.ps1 -Destination D:\ramos-backups
    .\scripts\backup.ps1 -Verify
#>
[CmdletBinding()]
param(
    [string]$Destination = "D:\ramos-backups",

    # Kept for a month. Long enough to notice a corruption that took a week to
    # surface, short enough that a home disk is not full of client holdings.
    [int]$RetentionDays = 31,

    # SELECT-only, BYPASSRLS. Not the runtime role, and not the owner either -
    # FORCE RLS binds the owner too.
    [string]$BackupUrl = $env:RAMOS_BACKUP_URL,

    # A role with CREATEDB, for -Verify's scratch database only.
    [string]$AdminUrl = $env:RAMOS_ADMIN_URL,

    [switch]$Verify
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Stamp = Get-Date -Format "yyyy-MM-dd_HHmmss"
$script:CopyFailures = $null

#: The tables whose counts must match after a restore. The four tenant-owned
#: ones are what row-level security filters, so they are exactly what a
#: wrong-role dump would have emptied; the shared reference tables are what
#: would still make such a dump exceed any plausible size floor.
$CountedTables = @(
    'tenant', 'app_user', 'tenant_membership',
    'portfolio', 'portfolio_version', 'position',
    'security', 'price_bar', 'security_enrichment',
    'audit_event', 'activity_event'
)

# ------------------------------------------------------------------- plumbing

function Find-PgTool {
    param([string]$Name)
    $found = Get-Command $Name -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    $candidates = Get-ChildItem "C:\Program Files\PostgreSQL" -Directory -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending
    foreach ($version in $candidates) {
        $path = Join-Path $version.FullName "bin\$Name"
        if (Test-Path $path) { return $path }
    }
    throw "$Name not found. Add PostgreSQL's bin directory to PATH."
}

function Resolve-BackupUrl {
    if ($BackupUrl) { return $BackupUrl }
    $envFile = Join-Path $RepoRoot '.env'
    if (Test-Path $envFile) {
        foreach ($line in Get-Content $envFile) {
            if ($line -match '^\s*RAMOS_BACKUP_URL\s*=\s*(.+)$') {
                $value = $Matches[1].Trim()
                if ($value) { return $value }
            }
        }
    }
    throw @"
No backup connection string.

    `$env:RAMOS_BACKUP_URL = "postgresql://ramos_backup:<password>@127.0.0.1:5432/ramos"

Deliberately NOT falling back to .env's DATABASE_URL. That is ramos_app, the
least-privilege runtime role, and it cannot dump this database at all - every
tenant table carries FORCE ROW LEVEL SECURITY. Falling back would turn a
missing setting into a confusing RLS error at 2am instead of this sentence.
"@
}

function Use-DbEnvironment {
    <# Put the connection into libpq's environment variables.

       A connection string handed to pg_dump.exe as an argument is visible to
       any other process on this machine for as long as it runs - Task
       Manager's command-line column, Get-CimInstance Win32_Process, Process
       Explorer. libpq reads PGPASSWORD and friends from the environment, which
       is per-process and is not listed alongside the command line.

       Used for EVERY invocation, including -Verify's psql and pg_restore
       calls. The first version fixed only the daily path and left the
       quarterly one - the one a human runs by hand, while logged in alongside
       everything else - passing the password on the command line ten times.
    #>
    param([string]$Url, [string]$Database)

    $parsed = [System.Uri]$Url
    $userinfo = $parsed.UserInfo -split ':', 2
    $env:PGHOST = $parsed.Host
    $env:PGPORT = if ($parsed.IsDefaultPort) { 5432 } else { $parsed.Port }
    $env:PGDATABASE = if ($Database) { $Database } else { $parsed.AbsolutePath.TrimStart('/') }
    if ($userinfo.Count -ge 1 -and $userinfo[0]) {
        $env:PGUSER = [System.Uri]::UnescapeDataString($userinfo[0])
    }
    if ($userinfo.Count -eq 2 -and $userinfo[1]) {
        $env:PGPASSWORD = [System.Uri]::UnescapeDataString($userinfo[1])
    }
}

function Clear-DbEnvironment {
    foreach ($name in 'PGHOST', 'PGPORT', 'PGDATABASE', 'PGUSER', 'PGPASSWORD') {
        Remove-Item "Env:\$name" -ErrorAction SilentlyContinue
    }
}

function Invoke-Native {
    <# Run a native executable; return its exit code and its stderr.

       Not `2>&1`. In Windows PowerShell 5.1 that wraps every stderr line in an
       ErrorRecord and, with $ErrorActionPreference = 'Stop', throws on the
       first one - before any exit-code check could run, so a careful diagnosis
       further down is unreachable and the operator gets a stack trace instead
       of an explanation.
    #>
    param([string]$Exe, [string[]]$Arguments)

    $errFile = Join-Path $env:TEMP "ramos-native-$([guid]::NewGuid().ToString('N')).err"
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $Exe @Arguments 2> $errFile
        $code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previous
    }
    $stderr = if (Test-Path $errFile) { Get-Content $errFile -Raw } else { "" }
    Remove-Item $errFile -ErrorAction SilentlyContinue
    return [pscustomobject]@{ Code = $code; Stderr = $stderr }
}

function Read-RowCounts {
    <# Row counts for $CountedTables, using whatever connection is in the
       environment right now.

       Must be run as the SAME role on both sides of a comparison. A BYPASSRLS
       role sees every tenant's rows; a scoped role with no `ramos.tenant_id`
       set sees ZERO on the four tenant-owned tables. Comparing one against the
       other would report a total mismatch on exactly the tables that matter,
       every time, correctly and uselessly.
    #>
    param([string]$Psql)

    $sql = ($CountedTables | ForEach-Object { "SELECT '$_' AS t, count(*) AS n FROM $_" }) -join " UNION ALL "
    $counts = @{}
    foreach ($line in (& $Psql -t -A -F '|' -v ON_ERROR_STOP=1 -c $sql)) {
        if ("$line" -match '^\s*([a-z_]+)\|(\d+)\s*$') { $counts[$Matches[1]] = [int]$Matches[2] }
    }
    return $counts
}

# --------------------------------------------------------------------- verify

function Invoke-Verify {
    $newest = Get-ChildItem (Join-Path $Destination "ramos-*.dump") -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $newest) { throw "No dump found in $Destination. Run a backup first." }

    if (-not $AdminUrl) {
        throw @"
-Verify needs a second connection string, and this is worth understanding
rather than working around.

ramos_backup is NOCREATEDB by design - a role that can read every tenant's rows
should not also be able to create databases. But verification restores into a
scratch database, which has to be created. So:

    `$env:RAMOS_ADMIN_URL = "postgresql://postgres:<password>@127.0.0.1:5432/postgres"

It is used for exactly two statements, CREATE DATABASE and DROP DATABASE. The
restore itself and every check run as ramos_backup.

Granting CREATEDB to ramos_backup instead would be one fewer variable and the
wrong trade.
"@
    }

    $backupUrl = Resolve-BackupUrl
    $psql = Find-PgTool 'psql.exe'
    $pgRestore = Find-PgTool 'pg_restore.exe'
    $scratch = "ramos_restore_check_$(Get-Date -Format 'HHmmss')"
    $liveDb = ([System.Uri]$backupUrl).AbsolutePath.TrimStart('/')

    Write-Host "Reading live row counts (as the backup role)" -ForegroundColor Cyan
    try {
        Use-DbEnvironment $backupUrl $liveDb
        $live = Read-RowCounts $psql
    }
    finally { Clear-DbEnvironment }
    if ($live.Count -ne $CountedTables.Count) {
        throw "expected $($CountedTables.Count) live row counts, got $($live.Count) - check that ramos_backup has SELECT on every table"
    }

    Write-Host "Restoring $($newest.Name) into $scratch" -ForegroundColor Cyan
    $started = Get-Date
    $created = $false
    try {
        Use-DbEnvironment $AdminUrl
        $r = Invoke-Native $psql @('-v', 'ON_ERROR_STOP=1', '-c', "CREATE DATABASE $scratch")
        Clear-DbEnvironment
        if ($r.Code -ne 0) {
            throw "could not create the scratch database - does RAMOS_ADMIN_URL's role have CREATEDB?`n$($r.Stderr)"
        }
        $created = $true

        # The restore, and its exit code IS checked. pg_restore does not stop
        # at the first error by default: it can print real ERROR lines, skip
        # objects, and still be followed by checks that happen to pass. The
        # first version filtered the word 'warning' out of the output and never
        # looked at the code at all - which is how "all checks passed" gets
        # printed over a broken restore. `--exit-on-error` makes it stop, and
        # the code is read either way.
        Use-DbEnvironment $backupUrl $scratch
        $r = Invoke-Native $pgRestore @(
            '--dbname', $scratch, '--no-owner', '--no-privileges',
            '--exit-on-error', $newest.FullName
        )
        if ($r.Code -ne 0) {
            throw "pg_restore failed (exit $($r.Code)):`n$($r.Stderr)"
        }

        Write-Host ""
        Write-Host "Row counts, live against restored:" -ForegroundColor Cyan
        $restored = Read-RowCounts $psql

        # Equality, not a floor. The first version checked `portfolios >= 1`,
        # which a restore that lost ninety-five per cent of the tenant data
        # passes without complaint.
        $failed = @()
        foreach ($table in $CountedTables) {
            $a = if ($live.ContainsKey($table)) { $live[$table] } else { -1 }
            $b = if ($restored.ContainsKey($table)) { $restored[$table] } else { -1 }
            $ok = ($a -ge 0 -and $a -eq $b)
            Write-Host ("  {0,-22} live {1,9}   restored {2,9}   {3}" -f $table, $a, $b, $(if ($ok) { 'match' } else { 'MISMATCH' })) `
                -ForegroundColor $(if ($ok) { 'DarkGreen' } else { 'Red' })
            if (-not $ok) { $failed += $table }
        }

        # Structure, not only rows. A restore that lost the policies would
        # leave a database with every row present and no tenant isolation.
        Write-Host ""
        Write-Host "Structure:" -ForegroundColor Cyan
        $structure = @(
            @{ Name = 'tables';         Sql = "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'"; Min = 40 },
            @{ Name = 'RLS forced';     Sql = "SELECT count(*) FROM pg_class WHERE relforcerowsecurity";                    Min = 27 },
            @{ Name = 'RLS policies';   Sql = "SELECT count(*) FROM pg_policies WHERE schemaname='public'";                 Min = 27 },
            @{ Name = 'triggers';       Sql = "SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal";                     Min = 1  },
            @{ Name = 'ramos_tenant()'; Sql = "SELECT count(*) FROM pg_proc WHERE proname='ramos_tenant'";                  Min = 1  },
            @{ Name = 'pgcrypto';       Sql = "SELECT count(*) FROM pg_extension WHERE extname='pgcrypto'";                 Min = 1  }
        )
        foreach ($check in $structure) {
            $raw = (& $psql -t -A -v ON_ERROR_STOP=1 -c $check.Sql)
            $n = 0; [void][int]::TryParse(("$raw").Trim(), [ref]$n)
            $ok = $n -ge $check.Min
            Write-Host ("  {0,-22} {1,9}   (need >= {2})   {3}" -f $check.Name, $n, $check.Min, $(if ($ok) { 'ok' } else { 'FAILED' })) `
                -ForegroundColor $(if ($ok) { 'DarkGreen' } else { 'Red' })
            if (-not $ok) { $failed += $check.Name }
        }

        $elapsed = [int]((Get-Date) - $started).TotalSeconds
        Write-Host ""
        if ($failed.Count) {
            throw "RESTORE VERIFICATION FAILED on: $($failed -join ', ')"
        }
        Write-Host "Restore verified in ${elapsed}s from $($newest.Name)." -ForegroundColor Green
        Write-Host "Record this: dump $($newest.Name), ${elapsed}s, every row count and structure check matched."
    }
    finally {
        Clear-DbEnvironment
        if ($created) {
            Use-DbEnvironment $AdminUrl
            $drop = Invoke-Native $psql @('-c', "DROP DATABASE IF EXISTS $scratch")
            Clear-DbEnvironment
            if ($drop.Code -eq 0) {
                Write-Host "Scratch database dropped." -ForegroundColor DarkGray
            } else {
                # Usually a connection still attached from the restore. Said
                # rather than assumed: this printed "dropped" unconditionally
                # before, and scratch databases accumulated unseen across runs.
                Write-Host "Scratch database $scratch could NOT be dropped -- remove it by hand." -ForegroundColor Yellow
                Write-Host $drop.Stderr -ForegroundColor Yellow
            }
        }
    }
}

# --------------------------------------------------------------------- backup

function Invoke-Backup {
    New-Item -ItemType Directory -Force $Destination | Out-Null
    $url = Resolve-BackupUrl
    $pgDump = Find-PgTool 'pg_dump.exe'
    $dump = Join-Path $Destination "ramos-$Stamp.dump"

    Write-Host "Dumping the database" -ForegroundColor Cyan
    try {
        Use-DbEnvironment $url
        $r = Invoke-Native $pgDump @('--format=custom', '--file', $dump)
    }
    finally { Clear-DbEnvironment }

    if ($r.Code -ne 0) {
        if ($r.Stderr) { Write-Host $r.Stderr -ForegroundColor Yellow }
        Remove-Item $dump -ErrorAction SilentlyContinue
        if ($r.Stderr -match 'row-level security policy') {
            throw @"

pg_dump was refused by row-level security, and this is the single most
important thing to understand about backing this database up.

Twenty-seven tables carry FORCE ROW LEVEL SECURITY. FORCE means the policies
apply to the table's OWNER too - that is the whole point of it, and it is what
makes tenant isolation hold even when the application connects as the role that
owns its tables. So no ordinary role, owner included, can read every row, and
pg_dump fails rather than silently omitting data.

Use a role that is exempt - read-only, and not a superuser:

    CREATE ROLE ramos_backup LOGIN PASSWORD '<long random>' BYPASSRLS;
    ALTER ROLE ramos_backup NOSUPERUSER NOCREATEDB NOCREATEROLE;
    GRANT CONNECT ON DATABASE ramos TO ramos_backup;
    GRANT USAGE ON SCHEMA public TO ramos_backup;
    GRANT SELECT ON ALL TABLES IN SCHEMA public TO ramos_backup;
    -- Sequences too: pg_dump reads each one's current value, and
    -- login_attempt.id is a bigserial in a schema otherwise all UUIDs, which
    -- is exactly why this line gets left out.
    GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO ramos_backup;
    -- and, as ramos_owner, so future migrations' tables are covered:
    ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO ramos_backup;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON SEQUENCES TO ramos_backup;

    `$env:RAMOS_BACKUP_URL = "postgresql://ramos_backup:<password>@127.0.0.1:5432/ramos"

DO NOT reach for pg_dump --enable-row-security to make this error go away. That
flag does not grant access; it dumps only the rows the connecting role can
currently see, which with no tenant scope set is none of them. It exits zero.
You would get a backup file, of the right shape, containing no client data, and
find out when you restored it.
"@
        }
        throw "pg_dump failed with exit code $($r.Code)"
    }

    $size = (Get-Item $dump).Length
    if ($size -lt 10KB) { throw "The dump is only $size bytes; treating that as a failure." }
    Write-Host ("  {0}  {1:N1} MB" -f (Split-Path $dump -Leaf), ($size / 1MB)) -ForegroundColor DarkGreen

    $files = Join-Path $Destination "ramos-files-$Stamp"
    New-Item -ItemType Directory -Force $files | Out-Null

    $dataDir = Join-Path $RepoRoot 'data'
    if (Test-Path $dataDir) {
        # The failure is surfaced, not swallowed. This directory holds the
        # Bloomberg master workbook -- the one artefact here nobody can rebuild,
        # and the one most likely to be locked, because the operator's own
        # workflow is to have it open in Excel. Printing "copied" over a file
        # that was not copied is precisely the reassurance a backup must never
        # give. The two copies below this one already fail loudly; this was the
        # odd one out.
        $copyErrors = @()
        Copy-Item "$dataDir\*" $files -Recurse -Force -ErrorAction SilentlyContinue -ErrorVariable +copyErrors
        if ($copyErrors.Count) {
            Write-Host "  data directory: $($copyErrors.Count) file(s) could NOT be copied" -ForegroundColor Red
            $copyErrors | ForEach-Object { Write-Host "    $($_.TargetObject)" -ForegroundColor Red }
            $script:CopyFailures = $copyErrors
        } else {
            Write-Host "  data directory copied" -ForegroundColor DarkGreen
        }
    } else {
        Write-Host "  no data directory to copy" -ForegroundColor Yellow
    }

    $template = Join-Path $RepoRoot 'services\analytics\src\ramos\export\assets\template.xlsx'
    if (Test-Path $template) {
        Copy-Item $template $files -Force
        Write-Host "  export template copied" -ForegroundColor DarkGreen
    }

    $migrations = Join-Path $RepoRoot 'services\analytics\src\ramos\db\migrations'
    if (Test-Path $migrations) {
        Copy-Item $migrations (Join-Path $files 'migrations') -Recurse -Force
        Write-Host "  migration history copied" -ForegroundColor DarkGreen
    }

    @"
Ramos backup $Stamp

  database   ramos-$Stamp.dump   ($([math]::Round($size / 1MB, 1)) MB, pg_dump --format=custom)
  files      ramos-files-$Stamp\ (data directory, export template, migrations)

NOT INCLUDED, deliberately: .env. It holds the session secret and the vendor
key, and a backup that carries them makes every copy a credential store. Back
it up separately, to wherever you keep passwords.

ALSO NOT INCLUDED, and it matters for disaster recovery: the ROLES. pg_dump of
one database never captures cluster-level roles, so ramos_owner, ramos_app and
ramos_backup - their passwords and their BYPASSRLS/NOCREATEDB attributes - must
be recreated by hand from docs/deployment.md before this dump can be restored
onto new hardware.

There is no migration-version table in this schema, by design: every migration
is idempotent and the runner keeps no ledger. After restoring, run
`python -m ramos.jobs.migrate` as ramos_owner to bring the database to a known
state. The migration sources as they stood at backup time are in
ramos-files-$Stamp\migrations\.

Restore with:
  pg_restore --dbname=<url> --no-owner --exit-on-error ramos-$Stamp.dump

Verify a backup restores before trusting it:
  .\scripts\backup.ps1 -Verify
"@ | Set-Content (Join-Path $Destination "ramos-$Stamp.txt") -Encoding utf8

    # Anchored to this script's own stamp format, so a file an operator happens
    # to leave in the backup folder whose name merely begins "ramos-" is not
    # swept up by the retention pass.
    $cutoff = (Get-Date).AddDays(-$RetentionDays)
    $old = Get-ChildItem $Destination -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -lt $cutoff -and $_.Name -match '^ramos-(files-)?\d{4}-\d{2}-\d{2}_\d{6}' }
    foreach ($item in $old) { Remove-Item $item.FullName -Recurse -Force }
    if ($old) { Write-Host "  removed $($old.Count) item(s) older than $RetentionDays days" -ForegroundColor DarkGray }

    if ($script:CopyFailures) {
        Add-Content (Join-Path $Destination "ramos-$Stamp.txt") @"

INCOMPLETE: $($script:CopyFailures.Count) file(s) in the data directory could not
be copied -- most likely the Bloomberg master workbook, held open by Excel. The
database dump itself is unaffected. Close Excel and re-run to capture them.
"@
        Write-Host "`nBacked up to $Destination, but INCOMPLETELY." -ForegroundColor Yellow
        throw "$($script:CopyFailures.Count) file(s) could not be copied -- see the manifest."
    }

    Write-Host "`nBacked up to $Destination" -ForegroundColor Green
    Write-Host "A backup is not valid until it has been restored. Run: .\scripts\backup.ps1 -Verify"
}

if ($Verify) { Invoke-Verify } else { Invoke-Backup }
