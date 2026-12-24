param([switch]$NoPause)

$ErrorActionPreference = 'Stop'
$exitCode = 0

try {
    # PSScriptRoot 始终指向当前脚本所在目录，双击或从其他目录运行都可用。
    Set-Location -LiteralPath $PSScriptRoot
    $python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'

    # 已有虚拟环境直接复用；首次运行才创建。
    if (-not (Test-Path -LiteralPath $python)) {
        if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
            throw '未找到 Python 启动器 py，请先安装 Python 3.10 或更高版本。'
        }
        & py -3 -m venv (Join-Path $PSScriptRoot '.venv')
        if ($LASTEXITCODE -ne 0) { throw '创建虚拟环境失败。' }
    }

    # 使用虚拟环境自己的 pip 安装项目依赖。
    & $python -m pip install -r (Join-Path $PSScriptRoot 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { throw '依赖安装失败，请查看上方 pip 输出。' }
    Write-Host '项目虚拟环境和依赖已准备完成。' -ForegroundColor Green
} catch {
    $exitCode = 1
    Write-Host "初始化失败：$($_.Exception.Message)" -ForegroundColor Red
} finally {
    # 从双击入口运行时保留窗口；被启动脚本调用时可以跳过等待。
    if (-not $NoPause) { [void](Read-Host '按回车键关闭窗口') }
}

if ($exitCode -ne 0) { exit $exitCode }
