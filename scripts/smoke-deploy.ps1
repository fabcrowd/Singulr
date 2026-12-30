# Post-deploy smoke checks for Singulr (health + verify page).
# Usage:
#   .\scripts\smoke-deploy.ps1
#   .\scripts\smoke-deploy.ps1 -BaseUrl https://your.duckdns.org

param(
    [string]$BaseUrl = "http://localhost:8000",
    [ValidateRange(0, 600)][int]$TimeoutSeconds = 90
)

$ErrorActionPreference = "Stop"
$BaseUrl = $BaseUrl.TrimEnd("/")

function Assert-Ok([string]$Name, [scriptblock]$Check) {
    Write-Host "==> $Name"
    & $Check
    Write-Host "OK: $Name"
}

Assert-Ok "GET /health" {
    $timer = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        try {
            $resp = Invoke-WebRequest -Uri "$BaseUrl/health" -UseBasicParsing -TimeoutSec 5
            $state = $resp.Content | ConvertFrom-Json
            if ($state.status -ne "ok" -or !$state.db_ok -or !$state.bot_configured) { break }
            if ($state.bot_running -is [bool] -and $state.bot_running) { break }
            $reason = "bot_running is false or missing"
        } catch {
            if ($_.Exception.Response) { throw }
            $reason = "health endpoint unreachable"
        }
        if ($timer.Elapsed.TotalSeconds -ge $TimeoutSeconds) { throw $reason }
        Start-Sleep -Seconds 5
    }
    if ($resp.StatusCode -ne 200) { throw "health status $($resp.StatusCode)" }
    $json = $resp.Content | ConvertFrom-Json
    if (-not $json.db_ok) { throw "db_ok is false" }
    if (-not $json.bot_configured) { throw "bot_configured is false" }
    # HTTP 200 can still be "degraded": a configuration mistake that the start-up log names.
    if ($json.status -ne "ok") {
        throw "health status is '$($json.status)' (see the start-up log): $($resp.Content)"
    }
    $rid = $resp.Headers["X-Request-ID"]
    if (-not $rid) { throw "missing X-Request-ID" }
}

Assert-Ok "GET /verify" {
    $resp = Invoke-WebRequest -Uri "$BaseUrl/verify" -UseBasicParsing
    if ($resp.StatusCode -ne 200) { throw "verify status $($resp.StatusCode)" }
    if ($resp.Content -notmatch "verify\.js") { throw "verify page missing verify.js" }
}

Assert-Ok "GET /static/verify.css" {
    $resp = Invoke-WebRequest -Uri "$BaseUrl/static/verify.css" -UseBasicParsing
    if ($resp.StatusCode -ne 200) { throw "verify.css status $($resp.StatusCode)" }
}

if ($env:ADMIN_API_KEY) {
    Assert-Ok "GET /api/admin/bans (admin key)" {
        $headers = @{ "X-Admin-Key" = $env:ADMIN_API_KEY }
        $resp = Invoke-WebRequest -Uri "$BaseUrl/api/admin/bans" -Headers $headers -UseBasicParsing
        if ($resp.StatusCode -ne 200) { throw "admin bans status $($resp.StatusCode)" }
    }
} else {
    Write-Host "SKIP: admin bans probe (ADMIN_API_KEY unset)"
}

Write-Host "ALL SMOKE CHECKS PASSED ($BaseUrl)"
