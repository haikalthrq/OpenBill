param(
    [Parameter(Mandatory = $true)]
    [string]$Url,
    [Parameter(Mandatory = $true)]
    [string]$Token,
    [int]$IntervalSec = 60,
    [switch]$NoLive,
    [switch]$KeepLocalHub,
    [string]$TaskName = "OpenBillPusher"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Entry = Join-Path $Root "openbill.py"
$CleanUrl = $Url.Trim().TrimEnd("/")

# Save push URL & token securely in ~/.openbill/openbill.json (NOT in Task Scheduler command line!)
$DataDir = Join-Path $env:USERPROFILE ".openbill"
New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
$CfgPath = Join-Path $DataDir "openbill.json"

$cfg = @{}
if (Test-Path $CfgPath) {
    try {
        $obj = Get-Content $CfgPath -Raw | ConvertFrom-Json
        foreach ($p in $obj.PSObject.Properties) { $cfg[$p.Name] = $p.Value }
    } catch { $cfg = @{} }
}
$cfg["push_target_url"] = $CleanUrl
$cfg["push_token"] = $Token.Trim()
$cfg["push_interval_sec"] = $IntervalSec
$cfg["live_probes_enabled"] = (-not $NoLive)
[System.IO.File]::WriteAllText($CfgPath, (($cfg | ConvertTo-Json -Depth 6) + "`n"), [System.Text.UTF8Encoding]::new($false))

# Stop local PC Hub task if switching cleanly to VPS Hub mode
if (-not $KeepLocalHub) {
    if (Get-ScheduledTask -TaskName "OpenBillHub" -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName "OpenBillHub" -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName "OpenBillHub" -Confirm:$false -ErrorAction SilentlyContinue
        Write-Host "Removed local 'OpenBillHub' task (dashboard is now hosted at $CleanUrl)."
    }
    Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -match 'openbill\.py' -and $_.CommandLine -match '\bserve\b'
    } | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

# Stop any previous pusher process
Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -match 'openbill\.py' -and $_.CommandLine -match '\bpush\b'
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

# Run one immediate backfill push synchronously so user gets instant confirmation
Write-Host "Running initial PC -> VPS sync to $CleanUrl ..."
$onceArgs = @($Entry, "push", "--once")
if ($NoLive) { $onceArgs += "--no-live" }
& python @onceArgs
if ($LASTEXITCODE -ne 0) {
    throw "Initial push failed (exit $LASTEXITCODE). Check URL, token, and VPS /api/v1/ingest."
}

# Register silent always-on Scheduled Task via pythonw.exe
$PyCmd = Get-Command pythonw -ErrorAction SilentlyContinue
if (-not $PyCmd) { $PyCmd = Get-Command python -ErrorAction Stop }
$PythonExe = $PyCmd.Source
$ArgParts = @("`"$Entry`"", "push")
if ($NoLive) { $ArgParts += "--no-live" }
$ArgString = $ArgParts -join " "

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
    -Description "OpenBill PC Auto-Push daemon (syncs local AI usage & quotas to remote VPS Hub)." `
    -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName
Write-Host "OpenBill PC Auto-Push active! Task '$TaskName' pushing every ${IntervalSec}s to $CleanUrl"
