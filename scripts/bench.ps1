# Run the join-check speed benchmark on a throwaway Postgres container (and SQLite).
# Arguments are passed on to bench_decision.py, e.g. --label after --compare baseline.json
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$name = "singulr-bench-$PID"
$password = [guid]::NewGuid().ToString('N')
$code = 1

try {
    # Passed through the environment so it never appears on a command line.
    $env:POSTGRES_PASSWORD = $password
    docker run -d --name $name -e POSTGRES_PASSWORD -p 127.0.0.1::5432 postgres:16-alpine | Out-Null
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

    $address = (docker port $name 5432/tcp | Select-Object -First 1)
    $port = $address.Split(':')[-1]
    $env:BENCH_DATABASE_URL = "postgresql+asyncpg://postgres:$password@127.0.0.1:$port/postgres"
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    & (Join-Path $root '.venv\Scripts\python.exe') (Join-Path $root 'scripts\bench_decision.py') @args
    $code = $LASTEXITCODE
}
finally {
    Remove-Item Env:POSTGRES_PASSWORD, Env:BENCH_DATABASE_URL -ErrorAction SilentlyContinue
    docker rm -f -v $name | Out-Null
}
exit $code
