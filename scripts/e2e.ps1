# Run the browser journeys against the fake Telegram server.
# Ends with "E2E: PASS" (exit 0) or "E2E: FAIL" (exit 1).
#   -Python  interpreter to use (else $env:E2E_PYTHON, else the repo venv)
#   -Workers parallel processes (pytest-xdist when installed, else one pytest per shard)
param(
    [string]$Python = "",
    [int]$Workers = [Math]::Max(1, [Math]::Min(8, [int]([Environment]::ProcessorCount / 2)))
)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

function Complete-E2e([bool]$Passed) {
    if ($Passed) { Write-Host "E2E: PASS"; exit 0 }
    Write-Host "E2E: FAIL"
    exit 1
}

if (-not $Python) { $Python = $env:E2E_PYTHON }
if (-not $Python) { $Python = Join-Path (Get-Location) ".venv\Scripts\python.exe" }
if (-not (Test-Path $Python)) {
    # A git worktree has no virtual environment of its own: use the main checkout's.
    $common = git rev-parse --path-format=absolute --git-common-dir
    $Python = Join-Path (Split-Path -Parent $common) '.venv\Scripts\python.exe'
}

$cache = Join-Path (Get-Location) "cache\e2e"
$script = Join-Path $cache "fingerprintjs.iife.min.js"
$pytestArgs = @("-m", "pytest", "tests/e2e", "-m", "e2e", "-q", "-rfE", "--tb=short",
    "--show-capture=no", "--confcutdir=tests/e2e", "-p", "no:cacheprovider")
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
    foreach ($old in "results*.jsonl", "shard-*.log", "shard-*.err", "admin_install_transcript.txt",
        "observations.txt", "transcripts", "observations", "logs") {
        Remove-Item -Recurse -Force (Join-Path $cache $old) -ErrorAction SilentlyContinue
    }

    $started = Get-Date
    & $Python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('xdist') else 1)"
    $xdist = $LASTEXITCODE -eq 0

    if ($xdist -or $Workers -le 1) {
        Write-Host "==> journeys ($Workers worker(s))"
        if ($Workers -gt 1) { $pytestArgs += @("-n", "$Workers") }
        & $Python @pytestArgs
        $exitCode = $LASTEXITCODE
        & $Python tests/e2e/report.py (Join-Path $cache "results.jsonl")
    }
    else {
        Write-Host "==> journeys ($Workers shards; install pytest-xdist for one shared run)"
        $shards = @()
        foreach ($i in 1..$Workers) {
            $env:E2E_RESULTS = Join-Path $cache "results-$i.jsonl"
            $process = Start-Process -FilePath $Python -PassThru -NoNewWindow `
                -ArgumentList ($pytestArgs + @("--shard", "$i/$Workers")) `
                -RedirectStandardOutput (Join-Path $cache "shard-$i.log") `
                -RedirectStandardError (Join-Path $cache "shard-$i.err")
            $null = $process.Handle  # without this ExitCode stays empty
            $shards += $process
        }
        Remove-Item Env:\E2E_RESULTS
        $exitCode = 0
        foreach ($i in 1..$Workers) {
            $shards[$i - 1].WaitForExit()
            Get-Content (Join-Path $cache "shard-$i.log") -Encoding UTF8 | Write-Host
            if ($shards[$i - 1].ExitCode -ne 0) { $exitCode = 1 }
        }
        $files = 1..$Workers | ForEach-Object { Join-Path $cache "results-$_.jsonl" }
        & $Python tests/e2e/report.py @files
    }
    if ($LASTEXITCODE -ne 0) { $exitCode = 1 }
    Write-Host ("==> wall time {0:n0} s" -f ((Get-Date) - $started).TotalSeconds)
}
catch {
    Write-Host "e2e run could not complete: $($_.Exception.Message)"
    $exitCode = 1
}

Complete-E2e ($exitCode -eq 0)
