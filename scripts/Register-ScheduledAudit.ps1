[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$python = Join-Path $project '.venv/Scripts/pythonw.exe'
$configDir = Join-Path $project 'local'
$dataDir = Join-Path $project 'data'
$taskName = 'ImageAudit-ScheduledReview'

if ((Get-TimeZone).Id -ne 'China Standard Time') {
    throw 'The Windows clock must use China Standard Time for these triggers.'
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'The local image-audit Python environment is missing.'
}
if (-not (Test-Path -LiteralPath (Join-Path $dataDir 'ledger/scheduled-image-audit.json') -PathType Leaf)) {
    throw 'Initialize the read-only baseline with run.cmd scheduled-audit --baseline-only first.'
}

$first = [datetime]::Today.AddHours(9).AddMinutes(30)
$triggers = 0..23 | ForEach-Object {
    New-ScheduledTaskTrigger -Daily -At $first.AddMinutes(30 * $_)
}
$arguments = '-m mye_c_automation scheduled-audit --config-dir "{0}" --data-root "{1}"' -f $configDir, $dataDir
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $project
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([timespan]::Zero)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers -Principal $principal `
    -Settings $settings -Description 'Image Audit runs every 30 minutes from 09:30 through 21:00 Beijing time.' -Force
