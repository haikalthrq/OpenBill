param(
    [string]$TaskName = "OpenBillPusher"
)

$ErrorActionPreference = "SilentlyContinue"

if (Get-ScheduledTask -TaskName $TaskName) {
    Stop-ScheduledTask -TaskName $TaskName
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed scheduled task '$TaskName'."
} else {
    Write-Host "Scheduled task '$TaskName' was not installed."
}

Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -match 'openbill\.py' -and $_.CommandLine -match '\bpush\b'
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force
    Write-Host "Stopped OpenBill Pusher process (PID $($_.ProcessId))."
}
