# Live stress test against Telegram's TEST servers. Commands: preflight, setup, run, report, teardown.
param([Parameter(Mandatory = $true)][string]$Command)

$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo ".venv\Scripts\python.exe"
Push-Location $repo
try {
    & $python -m scripts.sandbox $Command
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
