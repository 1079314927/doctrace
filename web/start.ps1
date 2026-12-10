param(
    [int]$Port = 8000
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (Test-Path ".\env.ps1") {
    . ".\env.ps1"
}

if (-not $env:LLM_API_KEY) {
    Write-Host "提示：未配置 LLM_API_KEY；网页仍可出五个候选，答案卡会自动降级。" -ForegroundColor Yellow
}

$python = Join-Path $root ".venv-doctrace\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw "找不到虚拟环境：$python"
}

Write-Host "DocTrace 本地网页：http://127.0.0.1:$Port"
Write-Host "只监听本机；按 Ctrl+C 停止。"
& $python -m uvicorn web.server:app --host 127.0.0.1 --port $Port --workers 1
