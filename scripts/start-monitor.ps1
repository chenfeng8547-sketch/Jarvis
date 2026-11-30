param([switch]$OpenBrowser)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$web = Join-Path $root 'web'
$node = (Get-Command node.exe).Source
$runner = Join-Path $web 'node_modules/next/dist/bin/next'
if (!(Test-Path -LiteralPath $runner) -or !(Test-Path -LiteralPath (Join-Path $web '.next/BUILD_ID'))) {
    throw '本机面板尚未构建。请在 web 目录运行 npm ci 和 npm run build。'
}
$data = Join-Path $root 'data'
New-Item -ItemType Directory -Path $data -Force | Out-Null
$connection = Get-NetTCPConnection -LocalPort 13107 -State Listen -ErrorAction SilentlyContinue
if (!$connection) {
    $env:JARVIS_MONITOR_LOCAL = '1'
    $env:JARVIS_DATA_DIR = $data
    $env:NEXT_TELEMETRY_DISABLED = '1'
    Start-Process -FilePath $node -ArgumentList @('"' + $runner + '"', 'start', '--hostname', '127.0.0.1', '--port', '13107') `
        -WorkingDirectory $web -WindowStyle Hidden -RedirectStandardOutput (Join-Path $data 'monitor-web.log') `
        -RedirectStandardError (Join-Path $data 'monitor-web-error.log') | Out-Null
    Write-Output '本机面板已在后台启动。'
} else {
    Write-Output '13107 端口已有服务，保留现有进程。'
}
if ($OpenBrowser) { Start-Process 'http://127.0.0.1:13107/jarvis' }
