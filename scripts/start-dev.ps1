param(
    [string]$HostAddress = "0.0.0.0",
    [int]$Port = 8101
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$VenvPython = Join-Path $ProjectRoot "venv\Scripts\python.exe"
$DotVenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"

if (Test-Path $VenvPython) {
    $Python = $VenvPython
} elseif (Test-Path $DotVenvPython) {
    $Python = $DotVenvPython
} else {
    throw "未找到虚拟环境 Python，请先在项目根目录创建 venv 或 .venv 并安装 requirements.txt"
}

Set-Location $ProjectRoot

& $Python -m uvicorn app.main:app `
    --host $HostAddress `
    --port $Port `
    --log-level info `
    --reload `
    --reload-dir app
