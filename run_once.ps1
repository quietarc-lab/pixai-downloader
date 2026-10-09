[CmdletBinding()]
param(
    [ValidatePattern('^\d{4}-\d{2}-\d{2}$')]
    [string]$MinimumCreatedDate = '2026-08-07',

    [ValidateRange(1, 32)]
    [int]$Workers = 8,

    [ValidateRange(5, 720)]
    [int]$MaxRuntimeMinutes = 60,

    [switch]$AllowFullscreen
)

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
$scriptPath = Join-Path $projectRoot 'pixai_downloader.py'
$logPath = Join-Path $projectRoot 'pixai-downloader.log'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Write-RunLog {
    param([string]$Message)

    $line = "$(Get-Date -Format o) INFO $Message`r`n"
    [System.IO.File]::AppendAllText($logPath, $line, $utf8NoBom)
}

function Stop-ChildProcessTree {
    param([System.Diagnostics.Process]$Process)

    if ($null -eq $Process) {
        return
    }

    try {
        $Process.Refresh()
        if (-not $Process.HasExited) {
            # The Python process starts the dedicated headless Chrome. Kill
            # only this run's tree; never target ordinary Chrome by name.
            & taskkill.exe /PID $Process.Id /T /F 2>$null | Out-Null
            $Process.WaitForExit(15000) | Out-Null
        }
    } catch {
        Write-RunLog "タイムアウト後の子プロセス終了中に例外を無視しました: $($_.Exception.Message)"
    }
}

$windowGuardAvailable = $false
try {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class PixAIWindowGuard
{
    [StructLayout(LayoutKind.Sequential)]
    public struct RECT
    {
        public int Left;
        public int Top;
        public int Right;
        public int Bottom;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct MONITORINFO
    {
        public int cbSize;
        public RECT rcMonitor;
        public RECT rcWork;
        public uint dwFlags;
    }

    [DllImport("user32.dll")]
    public static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll", SetLastError = true)]
    public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);

    [DllImport("user32.dll", SetLastError = true)]
    public static extern IntPtr MonitorFromWindow(IntPtr hWnd, uint dwFlags);

    [DllImport("user32.dll", SetLastError = true)]
    public static extern bool GetMonitorInfo(IntPtr hMonitor, ref MONITORINFO lpmi);

    [DllImport("user32.dll", EntryPoint = "GetWindowLongPtrW")]
    private static extern IntPtr GetWindowLongPtr64(IntPtr hWnd, int nIndex);

    [DllImport("user32.dll", EntryPoint = "GetWindowLongW")]
    private static extern IntPtr GetWindowLong32(IntPtr hWnd, int nIndex);

    public static long GetStyle(IntPtr hWnd)
    {
        return IntPtr.Size == 8
            ? GetWindowLongPtr64(hWnd, -16).ToInt64()
            : GetWindowLong32(hWnd, -16).ToInt32();
    }
}
'@ -ErrorAction Stop
    $windowGuardAvailable = $true
} catch {
    $windowGuardAvailable = $false
}

function Test-FullscreenForegroundWindow {
    if (-not $windowGuardAvailable) {
        return $false
    }

    $window = [PixAIWindowGuard]::GetForegroundWindow()
    if ($window -eq [IntPtr]::Zero) {
        return $false
    }

    $windowRect = New-Object 'PixAIWindowGuard+RECT'
    if (-not [PixAIWindowGuard]::GetWindowRect($window, [ref]$windowRect)) {
        return $false
    }

    $monitor = [PixAIWindowGuard]::MonitorFromWindow($window, 2)
    if ($monitor -eq [IntPtr]::Zero) {
        return $false
    }

    $monitorInfo = New-Object 'PixAIWindowGuard+MONITORINFO'
    $monitorInfo.cbSize = [Runtime.InteropServices.Marshal]::SizeOf($monitorInfo)
    if (-not [PixAIWindowGuard]::GetMonitorInfo($monitor, [ref]$monitorInfo)) {
        return $false
    }

    $monitorRect = $monitorInfo.rcMonitor
    $fillsMonitor =
        ([math]::Abs($windowRect.Left - $monitorRect.Left) -le 2) -and
        ([math]::Abs($windowRect.Top - $monitorRect.Top) -le 2) -and
        ([math]::Abs($windowRect.Right - $monitorRect.Right) -le 2) -and
        ([math]::Abs($windowRect.Bottom - $monitorRect.Bottom) -le 2)

    # A maximized ordinary window still has a caption; borderless/exclusive
    # full-screen games normally do not.
    $captionMask = [int64]0x00C00000
    $hasCaption = ([PixAIWindowGuard]::GetStyle($window) -band $captionMask) -ne 0
    return $fillsMonitor -and (-not $hasCaption)
}

if (-not $AllowFullscreen -and (Test-FullscreenForegroundWindow)) {
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $message = "$(Get-Date -Format o) INFO Full-screen foreground app detected; PixAI download deferred.`r`n"
    [System.IO.File]::AppendAllText($logPath, $message, $utf8NoBom)
    exit 0
}

if (-not (Test-Path -LiteralPath $scriptPath)) {
    throw "pixai_downloader.py was not found: $scriptPath"
}

if (Test-Path -LiteralPath $venvPython) {
    $pythonPath = $venvPython
} else {
    $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pythonCommand) {
        throw 'Python was not found. Complete the setup in README.md first.'
    }
    $pythonPath = $pythonCommand.Source
}

# Prevent overlapping scheduled and manual runs.
$mutexName = 'Local\PixAI.Downloader.Once'
$mutexCreated = $false
$mutex = New-Object System.Threading.Mutex($false, $mutexName, [ref]$mutexCreated)
if (-not $mutex.WaitOne(0)) {
    Write-Host 'Another PixAI download is already running; exiting.'
    $mutex.Dispose()
    exit 0
}

$exitCode = 1
$pythonProcess = $null
try {
    $pythonProcess = Start-Process `
        -FilePath $pythonPath `
        -ArgumentList @(
            $scriptPath,
            '--once',
            '--after-date', $MinimumCreatedDate,
            '--workers', $Workers,
            '--log-file', $logPath
        ) `
        -WorkingDirectory $projectRoot `
        -WindowStyle Hidden `
        -PassThru

    $deadline = [DateTime]::UtcNow.AddMinutes($MaxRuntimeMinutes)
    while ($true) {
        if ($pythonProcess.WaitForExit(1000)) {
            $exitCode = $pythonProcess.ExitCode
            break
        }

        if ([DateTime]::UtcNow -ge $deadline) {
            Write-RunLog "1回の実行が${MaxRuntimeMinutes}分を超えたため、詰まりと判断して専用プロセスを終了します。PID=$($pythonProcess.Id)"
            Stop-ChildProcessTree $pythonProcess
            $exitCode = 124
            break
        }
    }
} finally {
    if ($null -ne $pythonProcess) {
        $pythonProcess.Refresh()
        if (-not $pythonProcess.HasExited) {
            Stop-ChildProcessTree $pythonProcess
        }
    }
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}

exit $exitCode
