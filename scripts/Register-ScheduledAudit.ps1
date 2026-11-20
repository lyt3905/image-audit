[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $project 'run.cmd'
$python = Join-Path $project '.venv/Scripts/python.exe'
$dataDir = Join-Path $project 'data'
$taskName = 'ImageAudit-ScheduledReview'

if ((Get-TimeZone).Id -ne 'China Standard Time') {
    throw 'The Windows clock must use China Standard Time for these triggers.'
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'The local image-audit Python environment is missing.'
}
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw 'The image-audit batch launcher run.cmd is missing.'
}
if (-not (Test-Path -LiteralPath (Join-Path $dataDir 'ledger/scheduled-image-audit.json') -PathType Leaf)) {
    throw 'Initialize the read-only baseline with run.cmd scheduled-audit --baseline-only first.'
}

$first = [datetime]::Today.AddHours(9).AddMinutes(30)
$triggers = 0..23 | ForEach-Object {
    New-ScheduledTaskTrigger -Daily -At $first.AddMinutes(30 * $_)
}
$arguments = '/D /C call .\run.cmd scheduled-audit --config-dir .\local --data-root .\data'
$action = New-ScheduledTaskAction -Execute $env:ComSpec -Argument $arguments -WorkingDirectory $project
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([timespan]::Zero)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers -Principal $principal `
    -Settings $settings -Description 'Image Audit runs every 30 minutes from 09:30 through 21:00 Beijing time.' -Force
