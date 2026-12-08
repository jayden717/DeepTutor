param([string]$State = (Join-Path $PSScriptRoot '../data/system/model-gateway'))
$ErrorActionPreference = 'Stop'
$State = [IO.Path]::GetFullPath($State)
$PidFile = Join-Path $State 'gateway.pid'
if (!(Test-Path -LiteralPath $PidFile)) { Write-Output 'Gateway has no recorded process.'; exit 0 }
$GatewayProcessId = [int](Get-Content -LiteralPath $PidFile)
$Process = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $GatewayProcessId)
if (!$Process) { Write-Output 'Gateway is already stopped.'; exit 0 }
if ($Process.CommandLine -notlike '*family_gateway.cli*' -or $Process.CommandLine -notlike ('*' + $State + '*')) { throw 'Recorded PID belongs to another process.' }
Stop-Process -Id $GatewayProcessId
Write-Output 'Gateway stopped.'
