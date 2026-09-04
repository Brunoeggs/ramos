# Which Scheduled Task logon type can the Bloomberg agent actually run under?
#
# Run this ON THE BLOOMBERG WORKSTATION, as the operator account that will own
# the agent's credentials. It creates temporary tasks, runs the probe under each
# logon type, prints what worked, and removes everything it made.
#
# WHY IT EXISTS. "Run whether user is logged on or not" is the setting everybody
# reaches for, and it is not one setting. Windows offers it in two forms that
# differ in exactly the capability this agent depends on:
#
#   password stored          a BATCH logon. The profile loads, the DPAPI user
#                            master key is available, Credential Manager reads
#                            succeed. The account password is kept by the task
#                            service.
#
#   "Do not store password"  an S4U logon. The token carries no credentials, so
#                            the DPAPI master key cannot be unwrapped and
#                            Credential Manager reads come back EMPTY -- as an
#                            absence, not an error.
#
# The second failure is the nasty one: nothing logs a cause, and the operator
# sees "the API key was not found" for a key they can see in the Control Panel.
#
# WHAT WAS ALREADY MEASURED, on the development machine, so this script starts
# from evidence rather than from nothing:
#
#   * "Run only when user is logged on"  ->  ALL SEVEN CHECKS PASS.
#     Verified by creating the task, running it, and reading its output:
#     profile loaded, DPAPI round trip, API key visible, workbook directory
#     writable, singleton lock acquired, agent state readable, HTTPS reachable.
#     Task result 0.
#
#   * The S4U variant COULD NOT BE TESTED there: registering a task with
#     `-LogonType S4U` requires Administrator, and so does `schtasks /NP`.
#     Both returned "Access is denied" without elevation. That is why this
#     script asks for elevation and why the recommendation below is what it is.
#
# It also found a real defect in the agent, which is the argument for running it
# at all: the agent's HTTP client was not installing the OS certificate store,
# so on a machine behind a TLS-inspecting proxy every request failed with
# CERTIFICATE_VERIFY_FAILED before reaching Cloudflare. Fixed in
# `ramos/agent/client.py`. A Bloomberg workstation inside a firm's network is
# the most likely place to meet that.
#
# Pure ASCII, deliberately: Windows PowerShell 5.1 decodes a .ps1 without a BOM
# as ANSI, so a non-ASCII character becomes mojibake and can break a string.

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $RepoRoot "venv\Scripts\python.exe"
$Probe = Join-Path $PSScriptRoot "agent-startup-probe.py"

if (-not (Test-Path $Python)) { throw "No interpreter at $Python" }
if (-not (Test-Path $Probe)) { throw "No probe at $Probe" }

# Short working directory: schtasks refuses a /TR longer than 261 characters,
# which a repo path plus two arguments passes easily. Learned by hitting it.
$Work = Join-Path $env:USERPROFILE "ramos-agent-check"
New-Item -ItemType Directory -Force $Work | Out-Null

$IsAdmin = ([Security.Principal.WindowsPrincipal] `
    [Security.Principal.WindowsIdentity]::GetCurrent()
).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

function New-Wrapper([string]$Tag) {
    $path = Join-Path $Work "$Tag.cmd"
    $line = '"{0}" "{1}" "{2}\{3}.json" "{2}" > "{2}\{3}.log" 2>&1' -f `
        $Python, $Probe, $Work, $Tag
    Set-Content -Path $path -Value $line -Encoding ascii
    return $path
}

function Show-Result([string]$Tag, [string]$Label) {
    $log = Join-Path $Work "$Tag.log"
    Write-Host ""
    Write-Host "=== $Label ===" -ForegroundColor Cyan
    if (-not (Test-Path $log)) {
        Write-Host "  no output: the task did not run, or could not start." -ForegroundColor Red
        return $false
    }
    $text = Get-Content $log
    $failed = $false
    foreach ($line in $text) {
        if ($line -like "FAIL*") { Write-Host "  $line" -ForegroundColor Red; $failed = $true }
        else { Write-Host "  $line" -ForegroundColor Green }
    }
    return (-not $failed)
}

Write-Host "Ramos agent startup verification"
Write-Host "Account   : $env:USERDOMAIN\$env:USERNAME"
Write-Host "Elevated  : $IsAdmin"
Write-Host "Workspace : $Work"

# ---------------------------------------------------------------- mode A
Write-Host ""
Write-Host "Mode A: Run only when user is logged on (interactive token)"
$wrapperA = New-Wrapper "modeA"
schtasks /create /TN "RamosAgentCheckA" /TR "$wrapperA" /SC ONCE /ST 23:59 /F | Out-Null
schtasks /run /TN "RamosAgentCheckA" | Out-Null
Start-Sleep -Seconds 20
$okA = Show-Result "modeA" "Mode A - Run only when user is logged on"
schtasks /delete /TN "RamosAgentCheckA" /F | Out-Null

# ---------------------------------------------------------------- mode B
$okB = $null
$okS4U = $null

if (-not $IsAdmin) {
    Write-Host ""
    Write-Host "Mode B was NOT tested: registering a task that runs without an" -ForegroundColor Yellow
    Write-Host "interactive session needs Administrator. Re-run this elevated to" -ForegroundColor Yellow
    Write-Host "settle it. Until then, use Mode A -- it is verified working." -ForegroundColor Yellow
} else {
    # B1: stored password. A batch logon; the profile and DPAPI key load.
    Write-Host ""
    Write-Host "Mode B1: Run whether user is logged on or not, password STORED."
    Write-Host "You will be asked for this account's Windows password. It is handed"
    Write-Host "to the Task Scheduler service and is not stored by this script."
    $wrapperB = New-Wrapper "modeB"
    $secure = Read-Host -AsSecureString "Windows password for $env:USERNAME"
    $plain = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
        [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
    try {
        schtasks /create /TN "RamosAgentCheckB" /TR "$wrapperB" /SC ONCE /ST 23:59 `
            /RU "$env:USERNAME" /RP "$plain" /F | Out-Null
        schtasks /run /TN "RamosAgentCheckB" | Out-Null
        Start-Sleep -Seconds 20
        $okB = Show-Result "modeB" "Mode B1 - logged off, password stored (batch logon)"
        schtasks /delete /TN "RamosAgentCheckB" /F | Out-Null
    } finally {
        # Out of memory as soon as the task service has it.
        $plain = $null
        [GC]::Collect()
    }

    # B2: S4U. THE ONE EXPECTED TO FAIL, and the reason this script exists.
    Write-Host ""
    Write-Host "Mode B2: Run whether user is logged on or not, DO NOT store password (S4U)."
    $wrapperS = New-Wrapper "modeS4U"
    try {
        $action = New-ScheduledTaskAction -Execute $wrapperS
        $principal = New-ScheduledTaskPrincipal `
            -UserId "$env:COMPUTERNAME\$env:USERNAME" -LogonType S4U -RunLevel Limited
        Register-ScheduledTask -TaskName "RamosAgentCheckS4U" `
            -Action $action -Principal $principal -Force | Out-Null
        Start-ScheduledTask -TaskName "RamosAgentCheckS4U"
        Start-Sleep -Seconds 20
        $okS4U = Show-Result "modeS4U" "Mode B2 - logged off, S4U (no stored password)"
        Unregister-ScheduledTask -TaskName "RamosAgentCheckS4U" -Confirm:$false
    } catch {
        Write-Host "  could not register the S4U task: $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

# ---------------------------------------------------------------- verdict
Write-Host ""
Write-Host "================ RECOMMENDATION ================" -ForegroundColor Cyan
if ($okB -eq $true) {
    Write-Host "Use: Run whether user is logged on or not, and DO NOT tick"
    Write-Host "     'Do not store password'."
    Write-Host "Reason: it passed every check here, so DPAPI and Credential Manager"
    Write-Host "        are available under a batch logon on this machine."
} elseif ($okA -eq $true) {
    Write-Host "Use: Run only when user is logged on, triggered At log on."
    Write-Host "Reason: it is verified working on this machine, and the workflow it"
    Write-Host "        serves needs a logged-in human anyway -- Refresh All is a"
    Write-Host "        manual step at this desk. It also avoids storing the account"
    Write-Host "        password and cannot hit the S4U/DPAPI trap at all."
} else {
    Write-Host "Neither mode passed. Read the FAIL lines above before configuring" -ForegroundColor Red
    Write-Host "anything. Do NOT move the secrets to a file to work around it." -ForegroundColor Red
}
if ($okS4U -eq $false) {
    Write-Host ""
    Write-Host "Confirmed: the S4U variant ('Do not store password') does NOT work." -ForegroundColor Yellow
    Write-Host "Never select it. The agent will report a missing API key for a key" -ForegroundColor Yellow
    Write-Host "that is plainly there in the Control Panel." -ForegroundColor Yellow
}
Write-Host ""
Write-Host "Whatever you choose, the task must run as the account whose Credential"
Write-Host "Manager holds the secrets. SYSTEM and a service account cannot read them."

Remove-Item -Recurse -Force $Work -ErrorAction SilentlyContinue
