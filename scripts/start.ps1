<#
.SYNOPSIS
    Ramos launcher. Activates the virtualenv and runs a task.

.DESCRIPTION
    The real launcher logic. start.bat is a thin shim so double-clicking works.

    Why PowerShell rather than batch: the batch version needed process and port
    management, which cmd.exe is bad at. Worse, `call :label` nested inside a
    parenthesised dispatch block breaks cmd's label resolution intermittently
    ("The system cannot find the batch label specified"). Because a failed `call`
    is non-fatal, cleanup was silently skipped and a second server started
    alongside the first. Real functions and real error handling remove that whole
    class of bug.

.EXAMPLE
    .\scripts\start.ps1
    .\scripts\start.ps1 stop
    .\scripts\start.ps1 ingest AAPL MSFT
#>
[CmdletBinding()]
param(
    # Not a ValidateSet: an unknown task should produce a short, readable message
    # and the task list, not a wall of PowerShell binding noise.
    [Parameter(Position = 0)]
    [string]$Task = 'serve',

    [Parameter(Position = 1, ValueFromRemainingArguments = $true)]
    [string[]]$Rest = @(),

    [int]$Port = 8000,

    # 127.0.0.1 keeps the server on this machine. Pass 0.0.0.0 to serve the local
    # network — which is the first step toward the always-on host this is heading
    # for, and which needs authentication before it goes any further than that.
    [string]$BindHost = '127.0.0.1',

    [switch]$NoBrowser,

    # For an always-on host: the reloader runs a second process and restarts on
    # every file touch, which is right while developing and wrong for a server
    # that should just stay up.
    [switch]$NoReload
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Venv = Join-Path $RepoRoot 'venv'
$Py = Join-Path $Venv 'Scripts\python.exe'
$Analytics = Join-Path $RepoRoot 'services\analytics'
$AppMark = 'ramos.api.app'
$AppImport = 'ramos.api.app:app'

# ---------------------------------------------------------------------- output

function Write-Step { param([string]$Message) Write-Host $Message -ForegroundColor Cyan }
function Write-Ok { param([string]$Message) Write-Host "  $Message" -ForegroundColor DarkGreen }
function Write-Warn { param([string]$Message) Write-Host "  $Message" -ForegroundColor Yellow }
function Write-Err { param([string]$Message) Write-Host $Message -ForegroundColor Red }

# -------------------------------------------------------------------- preflight

function Assert-Environment {
    if (-not (Test-Path $Py)) {
        Write-Err "[ERROR] No virtualenv found at $Venv"
        Write-Host  "        Create one, then re-run:"
        Write-Host  "            python -m venv venv"
        Write-Host  "            venv\Scripts\python.exe -m pip install -e `"services/analytics[dev,api,db]`""
        exit 1
    }

    $envFile = Join-Path $RepoRoot '.env'
    if (-not (Test-Path $envFile)) {
        Write-Warn "[WARN] No .env found. Copying .env.example -> .env"
        Copy-Item (Join-Path $RepoRoot '.env.example') $envFile
        Write-Warn "       Set UW_API_KEY in .env before ingesting data."
    }

    & $Py -c 'import ramos' 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Err "[ERROR] The 'ramos' package is not installed in this virtualenv."
        Write-Host  "        Run: venv\Scripts\python.exe -m pip install -e `"services/analytics[dev,api,db]`""
        exit 1
    }
}

# ------------------------------------------------------------ process handling

function Get-PortOwners {
    <# PIDs listening on $Port. Empty when the port is free. #>
    try {
        return @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop |
            Select-Object -ExpandProperty OwningProcess -Unique)
    }
    catch {
        return @()
    }
}

function Get-ListeningPids {
    <# Every PID currently holding a listening TCP socket, on any port. #>
    try {
        return @(Get-NetTCPConnection -State Listen -ErrorAction Stop |
            Select-Object -ExpandProperty OwningProcess -Unique)
    }
    catch {
        return @()
    }
}

function Get-AppProcesses {
    <# Python processes whose command line runs OUR app. Scoped so we never touch
       an unrelated Python process. #>
    try {
        return @(Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction Stop |
            Where-Object { $_.CommandLine -and $_.CommandLine -like "*$AppMark*" })
    }
    catch {
        return @()
    }
}

function Get-AppOrphans {
    <#
        Processes running OUR app that belong to no live server.

        The definition matters, because two earlier versions of it were wrong in
        opposite directions.

        Every ramos process, unconditionally, was the first version. That killed a
        HEALTHY instance deliberately running on another port: `serve -Port 8011`
        tore down the server on 8000, which is precisely the wrong behaviour for a
        host meant to stay up.

        "Any process not holding a listening socket" was the second, and it was
        wrong too: `uvicorn --reload` runs a supervisor and a worker, and only one
        of the pair owns the socket. The other is a live server's parent, and
        killing it takes the whole tree down.

        So an orphan is a process that is neither serving nor related to something
        that is: not listening itself, not the parent of a listener, and not the
        child of one. What is left is the debris a crashed run leaves behind, which
        holds nothing and answers nothing.
    #>
    # Re-wrapped at the CALL SITE, not just inside the function. `return @(...)`
    # does not preserve an array: PowerShell unrolls the pipeline on return, so a
    # single item comes back as a scalar and an empty one comes back as $null.
    # Under `Set-StrictMode -Version Latest`, the `$null.Count` that follows is a
    # terminating error — which is how `stop` on a free port started failing with
    # "The property 'Count' cannot be found on this object" while still doing the
    # right thing. Same family as the Invoke-InAnalytics note further down: this
    # shell's return semantics are the trap in this file.
    $apps = @(Get-AppProcesses)
    if ($apps.Count -eq 0) { return @() }

    $listening = @(Get-ListeningPids)
    $serving = @($apps | Where-Object { $listening -contains $_.ProcessId })
    if ($serving.Count -eq 0) { return $apps }

    $servingPids = @($serving | Select-Object -ExpandProperty ProcessId)
    $servingParents = @($serving | Select-Object -ExpandProperty ParentProcessId)

    return @($apps | Where-Object {
        $servingPids -notcontains $_.ProcessId -and
        $servingParents -notcontains $_.ProcessId -and
        $servingPids -notcontains $_.ParentProcessId
    })
}

function Stop-ProcessTree {
    <#
        uvicorn --reload runs a reloader parent that owns the socket plus a worker
        child. Killing one leaves the other, so kill the tree.

        Two details worth keeping:
          * Skip if the PID is already gone. Killing a parent tree reaps its child,
            so a later attempt on that child would otherwise fail noisily.
          * Redirection happens INSIDE cmd. In PowerShell 5.1, `2>&1` on a native
            executable wraps each stderr line in an ErrorRecord and trips
            NativeCommandError even when the exit code is 0.
    #>
    param([int]$ProcessId)

    if (-not (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue)) {
        return $false
    }
    & cmd.exe /c "taskkill /F /T /PID $ProcessId >nul 2>&1"
    return (-not (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue))
}

function Stop-PreviousServer {
    <#
        Frees the port and clears orphans. Returns $true if we may proceed.

        A NON-Python owner is never killed: force-quitting an unrelated app that
        happens to use this port would be a destructive surprise, so we report it
        and stop instead.
    #>
    Write-Step "Stopping any previous server on ${BindHost}:${Port} ..."
    $stopped = 0

    foreach ($ownerPid in @(Get-PortOwners)) {
        if ($ownerPid -le 0) { continue }
        $proc = Get-Process -Id $ownerPid -ErrorAction SilentlyContinue
        if (-not $proc) {
            # An orphaned listening socket: the OS still reports it LISTENING but the
            # owning process is gone, so it cannot be killed. This is not benign.
            # Observed in practice: uvicorn then fails to bind and exits, while the
            # orphan keeps answering with whatever it last served. Silently shipping a
            # stale page is worse than refusing to start, so refuse.
            Write-Warn "[BLOCKED] Port $Port is held by an orphaned socket (PID $ownerPid,"
            Write-Warn "          no such process). It cannot be killed and will answer"
            Write-Warn "          requests with stale content, so starting here would serve"
            Write-Warn "          an out-of-date page."
            Write-Warn "          Fix: reboot to clear the socket, or run on another port:"
            Write-Warn "               powershell -File scripts\start.ps1 serve -Port 8010"
            return $false
        }
        if ($proc.ProcessName -notmatch 'python') {
            Write-Warn "[BLOCKED] Port $Port is held by PID $ownerPid ($($proc.ProcessName)),"
            Write-Warn "          which is not a Python server. Refusing to force-quit an"
            Write-Warn "          unrelated application. Close it, or pass -Port <n>."
            return $false
        }
        if (Stop-ProcessTree -ProcessId $ownerPid) {
            Write-Ok "stopped previous server PID $ownerPid ($($proc.ProcessName))"
            $stopped++
        }
        else {
            Write-Warn "could not stop PID $ownerPid ($($proc.ProcessName))"
        }
    }

    # Workers left behind by a crashed run: running our app, listening on nothing.
    # A healthy instance on a different port is deliberately excluded.
    foreach ($orphan in @(Get-AppOrphans)) {
        if (Stop-ProcessTree -ProcessId $orphan.ProcessId) {
            Write-Ok "stopped orphaned worker PID $($orphan.ProcessId)"
            $stopped++
        }
    }

    if ($stopped -gt 0) {
        # Wait for the socket to actually clear rather than assuming it has.
        for ($i = 0; $i -lt 20; $i++) {
            Start-Sleep -Milliseconds 150
            $live = @(@(Get-PortOwners) | Where-Object { Get-Process -Id $_ -ErrorAction SilentlyContinue })
            if ($live.Count -eq 0) { break }
        }
    }
    else {
        Write-Ok "nothing was running"
    }

    $script:StoppedCount = $stopped
    return $true
}

# ------------------------------------------------------------------------ tasks

function Invoke-Serve {
    if (-not (Stop-PreviousServer)) { exit 1 }

    $shown = if ($BindHost -eq '0.0.0.0') { 'localhost' } else { $BindHost }
    Write-Host ''
    Write-Host '============================================================'
    Write-Host ' Ramos'
    Write-Host "  Dashboard     http://${shown}:${Port}/"
    Write-Host "  Portfolios    http://${shown}:${Port}/portfolios"
    Write-Host "  Data spine    http://${shown}:${Port}/data-spine"
    Write-Host "  API docs      http://${shown}:${Port}/docs"
    if ($BindHost -eq '0.0.0.0') {
        Write-Host ''
        Write-Host '  Bound to 0.0.0.0: reachable from other machines on this network.' -ForegroundColor Yellow
        Write-Host '  There is no authentication yet. Do not expose this to the internet.' -ForegroundColor Yellow
    }
    Write-Host ''
    Write-Host ' This is a plain uvicorn server. The equivalent command is:'
    Write-Host "   venv\Scripts\python.exe -m uvicorn ramos.api.app:app --host $BindHost --port $Port" -ForegroundColor DarkGray
    Write-Host ''
    Write-Host ' Press CTRL+C to stop.'
    Write-Host '============================================================'
    Write-Host ''

    # Opening a browser is a CONVENIENCE, not part of the runtime. The server does
    # not know or care whether one is open, and `-NoBrowser` is the flag for
    # running it headless — which is what a machine serving this 24/7 wants.
    if (-not $NoBrowser) {
        # Wait until the port actually accepts a connection before opening the
        # browser, so the first request never lands on a half-started server.
        $waiter = @"
`$ErrorActionPreference='SilentlyContinue'
for (`$i=0; `$i -lt 60; `$i++) {
  `$c = New-Object System.Net.Sockets.TcpClient
  try { `$c.Connect('$BindHost', $Port); if (`$c.Connected) { `$c.Close(); Start-Process 'http://${BindHost}:${Port}/'; break } }
  catch { Start-Sleep -Milliseconds 400 }
  finally { `$c.Dispose() }
}
"@
        Start-Process powershell.exe -ArgumentList '-NoProfile', '-WindowStyle', 'Hidden', '-Command', $waiter | Out-Null
    }

    Push-Location $Analytics
    try {
        # --reload watches Python only. CSS and JS are served from disk on every
        # request and versioned by their own mtime, so editing them needs a browser
        # refresh and no restart.
        $reloadArgs = if ($NoReload) { @() } else { @('--reload', '--reload-dir', (Join-Path $Analytics 'src')) }
        & $Py -m uvicorn $AppImport --host $BindHost --port $Port @reloadArgs
    }
    finally {
        Pop-Location
        # CTRL+C can leave the reload child behind; make sure the port ends free.
        Write-Host ''
        [void](Stop-PreviousServer)
    }
}

function Invoke-Stop {
    if (-not (Stop-PreviousServer)) { exit 1 }
    if ($script:StoppedCount -gt 0) {
        Write-Host "Server stopped." -ForegroundColor Green
    }
    else {
        Write-Host "No server was running on port $Port."
    }
}

function Invoke-InAnalytics {
    <#
        Run the venv python inside services/analytics.

        The exit code is stashed in $script:LastRc rather than returned. A returned
        value would be indistinguishable from the command's own stdout: PowerShell
        treats everything a function writes to the success stream as its return
        value, so `exit (Invoke-InAnalytics ...)` silently swallowed all of pytest's
        output into the exit code.
    #>
    param([string[]]$Arguments)
    Push-Location $Analytics
    try {
        & $Py @Arguments
        $script:LastRc = $LASTEXITCODE
    }
    finally { Pop-Location }
}

function Show-Help {
    Write-Host ''
    Write-Host '  start.bat                     stop any previous server, then serve on :8000'
    Write-Host '  start.bat stop                stop a running server'
    Write-Host '  start.bat test                run the full test suite'
    Write-Host '  start.bat offline             run tests needing no DB or network'
    Write-Host '  start.bat ingest [TICKERS]    fetch + persist market data'
    Write-Host '  start.bat verify              run both verification jobs'
    Write-Host '  start.bat shell               shell with the venv active'
    Write-Host ''
    Write-Host '  start.bat migrate             apply migrations, then seed the registries'
    Write-Host '  start.bat account --email you@example.com'
    Write-Host '                                create or reset a sign-in account'
    Write-Host '  start.bat account --secret    print a session signing secret'
    Write-Host ''
    Write-Host '  First run, in order: migrate, then account --secret (into .env),'
    Write-Host '  then account --email. There is no default credential.'
    Write-Host ''
    Write-Host '  This launcher is optional. It frees the port and opens a browser;'
    Write-Host '  the application itself is an ordinary ASGI app:'
    Write-Host ''
    Write-Host '    venv\Scripts\python.exe -m uvicorn ramos.api.app:app --port 8000' -ForegroundColor DarkGray
    Write-Host ''
    Write-Host '  Serve the local network instead of just this machine:'
    Write-Host '  Before that: set RAMOS_SESSION_SECRET, leave RAMOS_ENV=production so'
    Write-Host '  the cookie is Secure, and put TLS in front. This is an application'
    Write-Host '  server, not a public ingress.'
    Write-Host '    powershell -File scripts\start.ps1 serve -BindHost 0.0.0.0' -ForegroundColor DarkGray
    Write-Host '  Run it headless, with no reloader (for an always-on host):'
    Write-Host '    powershell -File scripts\start.ps1 serve -NoBrowser -NoReload' -ForegroundColor DarkGray
    Write-Host ''
}

# ------------------------------------------------------------------- dispatch

$script:StoppedCount = 0
$script:LastRc = 0
$Task = $Task.ToLowerInvariant()
$known = @('serve', 'stop', 'test', 'offline', 'ingest', 'verify', 'shell',
           'migrate', 'account', 'help')

if ($Task -in @('help', '-h', '--help', '/?')) { Show-Help; exit 0 }

if ($Task -notin $known) {
    Write-Err "[ERROR] Unknown task '$Task'."
    Show-Help
    exit 1
}

Assert-Environment

switch ($Task) {
    'serve' { Invoke-Serve; exit 0 }
    'stop' { Invoke-Stop; exit 0 }
    'test' {
        Invoke-InAnalytics @('-m', 'pytest')
        exit $script:LastRc
    }
    'offline' {
        Invoke-InAnalytics @('-m', 'pytest', '-m', 'not database and not network')
        exit $script:LastRc
    }
    'verify' {
        Invoke-InAnalytics @('-m', 'ramos.jobs.verify_database')
        if ($script:LastRc -ne 0) { exit $script:LastRc }
        Write-Host ''
        Invoke-InAnalytics @('-m', 'ramos.jobs.verify_data_spine')
        exit $script:LastRc
    }
    'ingest' {
        Invoke-InAnalytics (@('-m', 'ramos.jobs.ingest') + $Rest)
        exit $script:LastRc
    }
    'migrate' {
        # Schema first, then the shipped registries. The seeder runs unscoped,
        # which is the only condition under which the row-level policy permits a
        # system row to be written — so it cannot happen from inside a request.
        Invoke-InAnalytics @('-m', 'ramos.jobs.migrate')
        if ($script:LastRc -ne 0) { exit $script:LastRc }
        Write-Host ''
        Invoke-InAnalytics @('-m', 'ramos.jobs.seed')
        exit $script:LastRc
    }
    'account' {
        # The deliberate way in. There is no default credential anywhere in this
        # application, so the first sign-in is created by somebody at the machine.
        Invoke-InAnalytics (@('-m', 'ramos.jobs.bootstrap') + $Rest)
        exit $script:LastRc
    }
    'shell' {
        Write-Host 'Virtualenv active. Type "exit" to leave.'
        Push-Location $Analytics
        try { & cmd.exe /k "`"$Venv\Scripts\activate.bat`"" }
        finally { Pop-Location }
        exit 0
    }
}
