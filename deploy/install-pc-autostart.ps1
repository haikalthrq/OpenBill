param(
    [int]$Port = 8787,
    [string]$BindHost = "127.0.0.1",
    [switch]$NoLive,
    [string]$TaskName = "OpenBillHub"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Entry = Join-Path $Root "openbill.py"

# Prefer pythonw.exe so OpenBill runs silently in the background without any console window
$PyCmd = Get-Command pythonw -ErrorAction SilentlyContinue
if (-not $PyCmd) {
    $PyCmd = Get-Command python -ErrorAction Stop
}
$PythonExe = $PyCmd.Source

$ArgParts = @("`"$Entry`"", "serve", "--host", $BindHost, "--port", "$Port")
if ($NoLive) { $ArgParts += "--no-live" }
$ArgString = $ArgParts -join " "

# Stop any previous manual openbill.py listening on the same port
Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -match 'openbill\.py' -and $_.CommandLine -match "--port\s+$Port\b"
} | ForEach-Object {
    Write-Host "Stopping existing OpenBill process (PID $($_.ProcessId))..."
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument $ArgString -WorkingDirectory $Root
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew
$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description "OpenBill AI agent token, quota, and spend monitoring dashboard (always-on)." `
    -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 2

try {
    $health = Invoke-RestMethod -Uri "http://${BindHost}:${Port}/api/health" -TimeoutSec 5
    Write-Host "OpenBill Always-On active! Task '$TaskName' running at http://${BindHost}:${Port} (v$($health.version), node=$($health.nodeName))"
} catch {
    Write-Warning "Task '$TaskName' registered and started, but health check did not respond yet. Try http://${BindHost}:${Port}/api/health in a few seconds."
}
