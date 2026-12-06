$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$pythonPath = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) {
    Write-Host '请先阅读 README.md 并在项目内创建虚拟环境、安装依赖。' -ForegroundColor Yellow
    exit 1
}
Write-Host '拾影已启动：http://127.0.0.1:8765  （Ctrl+C 停止）' -ForegroundColor Green
& $pythonPath -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8765
