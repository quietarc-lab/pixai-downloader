[CmdletBinding()]
param(
    [string]$TaskName = 'PixAI Downloader - after 2026-08-07'
)

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($task) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "タスクを削除しました: $TaskName"
} else {
    Write-Host "対象タスクはありません: $TaskName"
}
