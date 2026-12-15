# NEELDESK launcher for Windows PowerShell 5.1 and PowerShell 7.
# Usage:  .\neeldesk.ps1 setup | start | stop | status | preflight | ...
#
# If PowerShell refuses to run this script because scripts are disabled, run it like this (no admin needed):
#   powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 setup
# Administrator rights are needed only for:  .\neeldesk.ps1 install-service

$ErrorActionPreference = 'Continue'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $here

$venvPython = Join-Path $here '.venv\Scripts\python.exe'
$exe = $null
$prefix = @()

if (Test-Path -LiteralPath $venvPython) {
    $exe = $venvPython
}
elseif (Get-Command py -ErrorAction SilentlyContinue) {
    $exe = 'py'
    $prefix = @('-3')
}
elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $exe = 'python'
}

if ($null -eq $exe) {
    Write-Host 'Python was not found. Install it with:  winget install -e --id Python.Python.3.12'
    exit 1
}

& $exe @prefix -m neeldesk @args
exit $LASTEXITCODE
