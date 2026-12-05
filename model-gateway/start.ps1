param([string]$State = (Join-Path $PSScriptRoot '../data/system/model-gateway'))
$ErrorActionPreference = 'Stop'
$State = [IO.Path]::GetFullPath($State)
$Python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
$Config = Get-Content -Raw -LiteralPath (Join-Path $State 'config.json') | ConvertFrom-Json
$HealthUrl = 'http://' + $Config.host + ':' + $Config.port + '/healthz'
try {
    $Health = Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 2
    if ($Health.service -eq 'family-model-gateway') { Write-Output 'Gateway is already running.'; exit 0 }
} catch {}
$Arguments = @('-m', 'family_gateway.cli', '--state', ('"' + $State + '"'), 'serve')
$Process = Start-Process -FilePath $Python -ArgumentList $Arguments -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $State 'stdout.log') -RedirectStandardError (Join-Path $State 'stderr.log')
$Process.Id | Set-Content -LiteralPath (Join-Path $State 'gateway.pid')
for ($Attempt = 0; $Attempt -lt 30; $Attempt++) {
    Start-Sleep -Milliseconds 500
    try {
        $Health = Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 2
        if ($Health.service -eq 'family-model-gateway') { Write-Output ('Gateway ready at ' + $HealthUrl); exit 0 }
    } catch {}
    if ($Process.HasExited) { throw 'Gateway exited during startup. Inspect stderr.log.' }
}
throw 'Gateway did not become ready.'
