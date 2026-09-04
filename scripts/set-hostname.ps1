<#
.SYNOPSIS
    Put the production hostname into every place that needs it, in one step.

.DESCRIPTION
    The hostname was not decided when the deployment was prepared, so every
    file that needs it carries the placeholder RAMOS_PUBLIC_HOSTNAME. This
    replaces it everywhere and shows what changed.

    Needs no Administrator. Run it before the elevated script, or after -
    the elevated script takes -Hostname directly and does not read these files.

    Idempotent: run it again with a different name to change your mind.

.EXAMPLE
    .\scripts\set-hostname.ps1 -Hostname ramos.nestyield.com
    .\scripts\set-hostname.ps1 -Hostname ramos.nestyield.com -WhatIf
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$')]
    [string]$Hostname
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Placeholder = 'RAMOS_PUBLIC_HOSTNAME'

# Every file that carries the placeholder. Listed rather than globbed: a sweep
# over the repository would also rewrite this script, the deployment guide's
# own explanation of the placeholder, and any test that asserts on it.
$Targets = @(
    '.env',
    'cloudflared\config.yml'
)

$changed = @()
foreach ($relative in $Targets) {
    $path = Join-Path $RepoRoot $relative
    if (-not (Test-Path $path)) {
        Write-Host "  $relative - not present, skipped" -ForegroundColor DarkGray
        continue
    }
    $text = Get-Content $path -Raw
    if ($text -notmatch [regex]::Escape($Placeholder)) {
        # Already set, or set to something else. Report which, rather than
        # silently doing nothing.
        if ($relative -eq '.env' -and $text -match '(?m)^\s*RAMOS_ALLOWED_HOSTS\s*=\s*(\S+)') {
            Write-Host "  $relative - already set to $($Matches[1])" -ForegroundColor Yellow
        } else {
            Write-Host "  $relative - no placeholder found" -ForegroundColor Yellow
        }
        continue
    }
    $count = ([regex]::Matches($text, [regex]::Escape($Placeholder))).Count
    if ($PSCmdlet.ShouldProcess($relative, "replace $count occurrence(s) with $Hostname")) {
        # UTF-8 without a BOM. PowerShell 5.1's `-Encoding utf8` always writes
        # one, and Python's `_load_dotenv` reads .env with encoding="utf-8",
        # which does not strip it -- so the FIRST key in the file arrives as
        # "<BOM>KEY" -- an invisible character prepended to the key -- and is
        # silently never loaded.
        $updated = $text -replace [regex]::Escape($Placeholder), $Hostname
        [System.IO.File]::WriteAllText($path, $updated, (New-Object System.Text.UTF8Encoding($false)))
        Write-Host "  $relative - $count occurrence(s) set to $Hostname" -ForegroundColor DarkGreen
        $changed += $relative
    }
}

$cfg = Join-Path $RepoRoot 'cloudflared\config.yml'
if ((Test-Path $cfg) -and ((Get-Content $cfg -Raw) -match 'RAMOS_TUNNEL_UUID')) {
    Write-Host ""
    Write-Host "  NOTE: cloudflared\config.yml still has RAMOS_TUNNEL_UUID in it." -ForegroundColor Yellow
    Write-Host "  Replace it with the id from `cloudflared tunnel create`, or the" -ForegroundColor Yellow
    Write-Host "  tunnel will fail looking for a credentials file of that literal name." -ForegroundColor Yellow
}

Write-Host ""
if ($changed.Count) {
    Write-Host "Hostname set in $($changed.Count) file(s)." -ForegroundColor Green
} else {
    Write-Host "Nothing changed." -ForegroundColor Yellow
}

Write-Host @"

Next, in this order:

  1. Create the tunnel (needs your Cloudflare login):
         cloudflared tunnel login
         cloudflared tunnel create ramos-production
         cloudflared tunnel route dns ramos-production $Hostname

     Copy the tunnel's UUID into cloudflared\config.yml, then install it:
         cloudflared --config cloudflared\config.yml service install

  2. In the Cloudflare dashboard for this zone:
         SSL/TLS mode        Full        (not Flexible)
         Always Use HTTPS    on
         Rocket Loader       OFF   <- these three rewrite the HTML and
         Auto Minify (HTML)  OFF      silently break the hash-based CSP
         Email Obfuscation   OFF      this application depends on

  3. Verify from OUTSIDE the network - a phone on cellular, not this machine:
         curl -sSI https://$Hostname/login

     Expect content-security-policy, strict-transport-security,
     x-content-type-options, permissions-policy, x-frame-options: DENY.

  4. Confirm the direct ports are unreachable from outside:
         curl --max-time 5 http://<your-public-ip>:8000    -> must fail
         curl --max-time 5 http://<your-public-ip>:5432    -> must fail
"@ -ForegroundColor Cyan
