# Run the browser journeys against the fake Telegram server.
# Ends with "E2E: PASS" (exit 0) or "E2E: FAIL" (exit 1).
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

function Complete-E2e([bool]$Passed) {
    if ($Passed) { Write-Host "E2E: PASS"; exit 0 }
    Write-Host "E2E: FAIL"
    exit 1
}

$cache = Join-Path (Get-Location) "cache\e2e"
$script = Join-Path $cache "fingerprintjs.iife.min.js"
$results = Join-Path $cache "results.jsonl"
$exitCode = 1

try {
    New-Item -ItemType Directory -Force $cache | Out-Null
    if (-not (Test-Path $script)) {
        Write-Host "==> downloading FingerprintJS"
        $ProgressPreference = "SilentlyContinue"
        $partial = "$script.partial"
        Invoke-WebRequest -UseBasicParsing -Uri "https://openfpcdn.io/fingerprintjs/v4/iife.min.js" -OutFile $partial
        Move-Item -Force $partial $script
    }
    if (Test-Path $results) { Remove-Item -Force $results }

    Write-Host "==> journeys"
    & .\.venv\Scripts\python.exe -m pytest tests/e2e -m e2e -q -rfE --tb=short --confcutdir=tests/e2e -p no:cacheprovider
    $exitCode = $LASTEXITCODE
}
catch {
    Write-Host "e2e run could not complete: $($_.Exception.Message)"
}

if ((Test-Path $results) -and (Get-Item $results).Length -gt 0) {
    Write-Host "==> results"
    Get-Content $results -Encoding UTF8 |
        ForEach-Object { $_ | ConvertFrom-Json } |
        Format-Table journey, profile, outcome, seconds -AutoSize |
        Out-String |
        Write-Host
}

Complete-E2e ($exitCode -eq 0)
