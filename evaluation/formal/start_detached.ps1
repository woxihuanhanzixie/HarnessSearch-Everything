[CmdletBinding()]
param(
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$')]
    [string]$Id = 'formal-20261127',
    [switch]$DryRun,
    [string]$OfflineRoot
)
$ErrorActionPreference = 'Stop'
$project = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$python = (Resolve-Path (Join-Path $project '.venv\Scripts\python.exe')).Path
$entry = Join-Path $PSScriptRoot 'run.py'
$arguments = @('-B', '-u', '-X', 'utf8', ('"{0}"' -f $entry), 'run', '--plan', '--id', $Id, '--console-log')
$private = Join-Path $project "data\experiments\$Id"
if ($DryRun) {
    if (-not $OfflineRoot) { $OfflineRoot = Join-Path ([IO.Path]::GetTempPath()) 'hs-formal-offline' }
    $rootPath = [IO.Path]::GetFullPath($OfflineRoot)
    $arguments += @('--dry-run', '--offline-root', ('"{0}"' -f ($rootPath.TrimEnd('\') + '\.')))
    $private = Join-Path $rootPath "private\$Id"
} elseif ($OfflineRoot) {
    throw 'OfflineRoot requires DryRun'
}
# The worker owns both state.json and the append-only UTF-8 log, including across restarts.
$launcher = Start-Process -FilePath $python -ArgumentList $arguments -WorkingDirectory $project -WindowStyle Hidden -PassThru
if ($launcher.WaitForExit(600) -and $launcher.ExitCode -ne 0) {
    throw "Worker exited with code $($launcher.ExitCode). See $private\console.log"
}
$statusArgs = "status --id $Id"
if ($DryRun) { $statusArgs += ' --dry-run --offline-root "{0}"' -f $rootPath }
Write-Output "Launcher PID $($launcher.Id). Worker PID and progress: run.py $statusArgs"
Write-Output "Log: $private\console.log"
