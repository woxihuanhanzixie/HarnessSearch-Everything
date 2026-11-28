[CmdletBinding()]
param([switch]$Yes, [switch]$NoMcp, [switch]$RecallRule,
      [ValidateSet('codex','claude','agy')][string]$Client, [string[]]$Roots)

$ErrorActionPreference = 'Stop'
$indexRoots = @(foreach ($dir in $Roots) { (Resolve-Path -LiteralPath $dir).Path })
Push-Location -LiteralPath $PSScriptRoot
try {
    $python = (Get-Command python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    & $python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.11+ required.' }
    $venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (!(Test-Path -LiteralPath $venvPython)) {
        & $python -m venv .venv
        if ($LASTEXITCODE -ne 0) { throw 'venv creation failed.' }
    }
    & $venvPython -m pip install -e .
    if ($LASTEXITCODE -ne 0) { throw 'Editable install failed.' }
    $initArgs = @('init')
    if ($Yes) { $initArgs += '--yes' }
    if ($NoMcp) { $initArgs += '--no-mcp' }
    if ($RecallRule) { $initArgs += '--recall-rule' }
    if ($Client) { $initArgs += '--client', $Client }
    if ($indexRoots.Count) { $initArgs += '--roots'; $initArgs += $indexRoots }
    & (Join-Path $PSScriptRoot '.venv\Scripts\harnesssearch.exe') @initArgs
    if ($LASTEXITCODE -ne 0) { throw 'HarnessSearch init failed.' }
} finally {
    Pop-Location
}
