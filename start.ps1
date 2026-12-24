param([switch]$NoPause)

$ErrorActionPreference = 'Stop'
$exitCode = 0

try {
    # 从脚本目录运行，避免从快捷方式启动时找不到 app.py 或 .env。
    Set-Location -LiteralPath $PSScriptRoot
    $python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'

    # 缺少虚拟环境时先初始化，初始化失败就停止启动。
    if (-not (Test-Path -LiteralPath $python)) {
        & (Join-Path $PSScriptRoot 'setup.ps1') -NoPause
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $python)) {
            throw '初始化失败，请先运行 setup.bat 查看原因。'
        }
    }

    # 服务成功绑定端口后自动打开浏览器；-u 让日志立即显示。
    & $python -u (Join-Path $PSScriptRoot 'app.py') --open-browser
    if ($LASTEXITCODE -ne 0) { throw '服务启动失败，请查看上方 Python 错误信息。' }
} catch {
    $exitCode = 1
    Write-Host "启动失败：$($_.Exception.Message)" -ForegroundColor Red
} finally {
    # 服务退出或启动失败后保留窗口，便于阅读错误信息。
    if (-not $NoPause) { [void](Read-Host '按回车键关闭窗口') }
}

if ($exitCode -ne 0) { exit $exitCode }
