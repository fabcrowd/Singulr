# Run the typing-rhythm evaluation. A report, not a gate. Needs the CMU file from balance.ps1.
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
& (Join-Path $root '.venv\Scripts\python.exe') (Join-Path $root 'scripts\rhythm_eval.py')
exit $LASTEXITCODE
