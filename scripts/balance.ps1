# Run the join-verification balance simulator. A report, not a gate.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$dir = Join-Path $root 'cache\balance'
$data = Join-Path $dir 'DSL-StrongPasswordData.csv'

if (-not (Test-Path $data)) {
    New-Item -ItemType Directory -Force $dir | Out-Null
    $part = "$data.part"
    $ProgressPreference = 'SilentlyContinue'
    Invoke-WebRequest -UseBasicParsing -OutFile $part `
        -Uri 'https://www.cs.cmu.edu/~keystroke/DSL-StrongPasswordData.csv'
    Move-Item -Force $part $data
}

$ErrorActionPreference = 'Continue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    # A git worktree has no virtual environment of its own: use the main checkout's.
    $common = git -C $root rev-parse --path-format=absolute --git-common-dir
    $python = Join-Path (Split-Path -Parent $common) '.venv\Scripts\python.exe'
}
& $python (Join-Path $root 'scripts\balance.py')
exit $LASTEXITCODE
