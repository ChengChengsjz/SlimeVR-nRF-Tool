# 把 slimevr_tool.py 打包成单文件 exe（输出到 scripts\SlimeVRTool.exe）
# 用法：powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-exe.ps1
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$src = Join-Path $PSScriptRoot 'slimevr_tool.py'

if (-not (Test-Path $src)) { throw "找不到源码: $src" }

$py = 'C:\Users\ChengCheng\AppData\Local\Programs\Python\Python312\python.exe'
if (-not (Test-Path $py)) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) { throw '找不到 python' }
    $py = $cmd.Source
}
# 确认该解释器装了 PyInstaller / pyserial
& $py -c "import PyInstaller, serial" 2>$null
if ($LASTEXITCODE -ne 0) {
    throw "解释器 $py 缺少 PyInstaller 或 pyserial，请先：`n  $py -m pip install pyinstaller pyserial"
}

$work = Join-Path $root 'build\pyi'

Push-Location $PSScriptRoot
try {
    & $py -m PyInstaller --noconfirm --clean --onefile --console `
        --name SlimeVRTool `
        --distpath $work `
        --workpath $work `
        --specpath $work `
        $src
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 失败 ($LASTEXITCODE)" }

    $built = Join-Path $work 'SlimeVRTool.exe'
    if (-not (Test-Path $built)) { throw "没有生成 $built" }

    $out = Join-Path $root 'SlimeVRTool.exe'
    if (Test-Path $out) {
        # 正在运行会被占用，给出明确提示而不是一串 IOException
        try { Remove-Item $out -Force } catch {
            throw "$out 正在被占用（先关掉已经打开的 SlimeVRTool.exe 再重编）"
        }
    }
    Copy-Item -LiteralPath $built -Destination $out -Force
    # 清掉中间产物，避免误启动 build\pyi 里那份（它旁边没有 tool.config.json）
    Remove-Item -LiteralPath $built -Force -ErrorAction SilentlyContinue
    Write-Host ("[ok] {0}  ({1:N1} MB)" -f $out, ((Get-Item $out).Length / 1MB)) -ForegroundColor Green
} finally {
    Pop-Location
}
