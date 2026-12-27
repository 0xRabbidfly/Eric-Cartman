<#
Start the morning sheet's watcher at every Windows sign-in.
  install.ps1           register it and start it now
  install.ps1 -Remove   stop it and take it off again (your notes and settings stay)
#>
param([switch]$Remove)
$ErrorActionPreference = 'Stop'
$name = 'MorningSheet'

$old = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($old) { Stop-ScheduledTask -TaskName $name }
if ($Remove) {
    if ($old) { Unregister-ScheduledTask -TaskName $name -Confirm:$false }
    Write-Host 'The morning sheet is off.'
    return
}

$python = & python -c "import sys, webview, pystray, PIL; print(sys.executable)"
if ($LASTEXITCODE) { throw 'Missing packages. Run: python -m pip install pywebview pystray pillow' }
$pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
$user = "$env:USERDOMAIN\$env:USERNAME"

$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$PSScriptRoot\app.py`"" -WorkingDirectory $PSScriptRoot
# The 5:30 start brings it back if it was quit or crashed; it does nothing when already running.
$triggers = (New-ScheduledTaskTrigger -AtLogOn -User $user), (New-ScheduledTaskTrigger -Daily -At 5:30AM)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -DontStopOnIdleEnd -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Settings $settings -Principal $principal `
    -Description 'Shows the morning sheet: a daily summary that stays on screen until dismissed.' -Force | Out-Null
Start-ScheduledTask -TaskName $name
Write-Host 'The morning sheet is on, and will start each time you sign in.'
