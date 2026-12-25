param(
    [int]$Port = 8787,
    [string]$BindHost = "127.0.0.1",
    [switch]$NoLive
)

$Root = Split-Path -Parent $PSScriptRoot

# Stop any stale openbill.py already listening on the same port so edits take effect cleanly
Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -match 'openbill\.py' -and $_.CommandLine -match "--port\s+$Port\b"
} | ForEach-Object {
    Write-Host "Stopping previous OpenBill process (PID $($_.ProcessId)) on port $Port..."
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

$ArgsList = @("$Root\openbill.py", "serve", "--host", $BindHost, "--port", "$Port")
if ($NoLive) { $ArgsList += "--no-live" }

Write-Host "Starting OpenBill Hub at http://${BindHost}:${Port} ..."
python @ArgsList
