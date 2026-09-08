$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$venvPython = Join-Path $projectRoot ".venv\Scripts\python.exe"

if (Test-Path -LiteralPath $venvPython) {
    $pythonPath = $venvPython
} else {
    $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pythonCommand) {
        throw "Pythonが見つかりません。README.mdのセットアップを先に実行してください。"
    }
    $pythonPath = $pythonCommand.Source
}

$scriptPath = Join-Path $projectRoot "pixai_downloader.py"
$logPath = Join-Path $projectRoot "pixai-downloader.log"

Start-Process `
    -FilePath $pythonPath `
    -ArgumentList @($scriptPath, "--watch", "--log-file", $logPath) `
    -WorkingDirectory $projectRoot `
    -WindowStyle Hidden

Write-Host "PixAIダウンローダーをバックグラウンドで起動しました。ログ: $logPath"
