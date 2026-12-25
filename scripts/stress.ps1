# Load run of the real app on a throwaway Postgres container and the fake Telegram server.
# Takes a few minutes; not part of pytest or CI. Arguments go to stress.py, e.g. --scale 0.2
#   $env:E2E_PYTHON  interpreter to use (else the repo venv)
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$name = "singulr-load-$PID"
$password = [guid]::NewGuid().ToString('N')
$code = 1

$Python = $env:E2E_PYTHON
if (-not $Python) { $Python = Join-Path $root '.venv\Scripts\python.exe' }
if (-not (Test-Path $Python)) {
    # A git worktree has no virtual environment of its own: use the main checkout's.
    $common = git -C $root rev-parse --path-format=absolute --git-common-dir
    $Python = Join-Path (Split-Path -Parent $common) '.venv\Scripts\python.exe'
}

try {
    # Passed through the environment so it never appears on a command line.
    $env:POSTGRES_PASSWORD = $password
    docker run -d --name $name -e POSTGRES_PASSWORD -e POSTGRES_DB=singulr_load_e2e `
        -p 127.0.0.1::5432 postgres:16 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'docker run failed' }
    Remove-Item Env:POSTGRES_PASSWORD

    # Over TCP: the image's first-start server listens on the socket only.
    $ready = $false
    foreach ($attempt in 1..60) {
        docker exec $name pg_isready -q -h 127.0.0.1 -U postgres
        if ($LASTEXITCODE -eq 0) { $ready = $true; break }
        Start-Sleep -Seconds 1
    }
    if (-not $ready) { throw 'Postgres did not become ready' }

    $port = (docker port $name 5432/tcp | Select-Object -First 1).Split(':')[-1]
    $env:STRESS_DATABASE_URL = "postgresql+asyncpg://postgres:$password@127.0.0.1:$port/singulr_load_e2e"
    $env:PYTHONUTF8 = '1'
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    & $Python (Join-Path $root 'scripts\stress.py') @args
    $code = $LASTEXITCODE
}
finally {
    Remove-Item Env:POSTGRES_PASSWORD, Env:STRESS_DATABASE_URL -ErrorAction SilentlyContinue
    docker rm -f -v $name | Out-Null
}
exit $code
