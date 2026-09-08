[CmdletBinding()]
param(
    [ValidateRange(5, 1440)]
    [int]$IntervalMinutes = 10,

    [ValidatePattern('^\d{4}-\d{2}-\d{2}$')]
    [string]$MinimumCreatedDate = '2026-08-07',

    [string]$TaskName = 'PixAI Downloader - after 2026-08-07'
)

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$runOncePath = Join-Path $projectRoot 'run_once.ps1'
$launcherPath = Join-Path $projectRoot 'run_once.vbs'
$profilePath = Join-Path $projectRoot '.pixai-chrome-profile'

if (-not (Test-Path -LiteralPath $runOncePath)) {
    throw "run_once.ps1 が見つかりません: $runOncePath"
}
if (-not (Test-Path -LiteralPath $launcherPath)) {
    throw "run_once.vbs が見つかりません: $launcherPath"
}
if (-not (Test-Path -LiteralPath $profilePath)) {
    throw "先に専用プロファイルへログインしてください: python pixai_downloader.py --login"
}

$wscriptPath = (Get-Command wscript.exe -ErrorAction Stop).Source
$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$actionArguments = @(
    '//B'
    '//NoLogo'
    "`"$launcherPath`""
    $MinimumCreatedDate
) -join ' '

$action = New-ScheduledTaskAction `
    -Execute $wscriptPath `
    -Argument $actionArguments `
    -WorkingDirectory $projectRoot

$trigger = New-ScheduledTaskTrigger `
    -Once `
    -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) `
    -RepetitionDuration (New-TimeSpan -Days 3650)

$principal = New-ScheduledTaskPrincipal `
    -UserId $currentUser `
    -LogonType Interactive `
    -RunLevel Limited

$settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -StartWhenAvailable

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description "PixAIの${MinimumCreatedDate}より後に生成された未取得画像を${IntervalMinutes}分間隔で保存します。" `
    -Force `
    -ErrorAction Stop | Out-Null

Write-Host "タスクを登録しました: $TaskName"
Write-Host "間隔: ${IntervalMinutes}分 / 対象: 日本時間${MinimumCreatedDate}より後"
