$ErrorActionPreference = 'Stop'
$TaskName = 'DeepTutor Family Model Gateway'
$Account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$Launcher = Join-Path $PSScriptRoot 'start.ps1'
$PowerShell = (Get-Command powershell.exe).Source
$Action = New-ScheduledTaskAction -Execute $PowerShell -Argument ('-NoProfile -WindowStyle Hidden -File "' + $Launcher + '"') -WorkingDirectory $PSScriptRoot
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $Account
$Principal = New-ScheduledTaskPrincipal -UserId $Account -LogonType Interactive -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 2)
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings -Description 'Start the independent local model gateway when Jayden signs in to Windows.' -Force | Select-Object TaskName,State
