param(
    [string]$FirmwareRoot = '',   # 固件仓库根目录（含 SlimeVR-Tracker-nRF / patches / build）
    [switch]$Pristine,
    [switch]$Daxiong   # 为 Daxiong NICE NANO 等带 SoftDevice 的板子构建（应用基址 0x26000，产物带 -daxiong 后缀）
)

# 编译排障专用固件（假传感器数据：三相加速度 / 45° 斜轴陀螺仪 / XY 平面磁力计）
# 产物：build\fake.uf2（本厂板） / build\fake-daxiong.uf2（-Daxiong）
$ErrorActionPreference = 'Stop'

$CC         = if ($FirmwareRoot) { (Resolve-Path $FirmwareRoot).Path } else { Split-Path $PSScriptRoot -Parent }
if (-not (Test-Path (Join-Path $CC 'SlimeVR-Tracker-nRF'))) { throw "固件仓库路径无效: $CC" }
$APP        = Join-Path $CC 'SlimeVR-Tracker-nRF'
$PATCH_DIR  = Join-Path $CC 'patches\tracker'
$OUT_DIR    = Join-Path $CC 'build'
$WORK_DIR   = if ($Daxiong) { Join-Path $OUT_DIR '.work-fake-daxiong' } else { Join-Path $OUT_DIR '.work-fake' }
$TOOLCHAIN  = 'C:\ncs\toolchains\c1a76fddb2'
$BOARD      = 'promicro_uf2/nrf52840/stackedspi'

$NRFUTIL = 'C:\Users\ChengCheng\AppData\Local\Programs\nrfconnect\resources\app.asar.unpacked\resources\nrfutil-sandboxes\8.1.1\93-series\0.1.2\bin\nrfutil.exe'
if (-not (Test-Path $NRFUTIL)) {
    $hit = Get-ChildItem "$env:LOCALAPPDATA\Programs\nrfconnect" -Recurse -Filter nrfutil.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $hit) { throw "找不到 nrfutil.exe" }
    $NRFUTIL = $hit.FullName
}

if (-not (Test-Path $APP)) { throw "找不到应用仓库: $APP" }
New-Item -ItemType Directory -Force -Path $OUT_DIR, $WORK_DIR | Out-Null

& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'apply-patches.ps1') `
    -RepoDir $APP -PatchDir $PATCH_DIR
if ($LASTEXITCODE -ne 0) { throw '补丁应用失败，构建中止' }

$westArgs = @('build', '--board', $BOARD, '--build-dir', $WORK_DIR)
if ($Pristine) { $westArgs += '--pristine=always' }
$westArgs += 'SlimeVR-Tracker-nRF'
$westArgs += '--'
$westArgs += "-DBOARD_ROOT=$APP"
$westArgs += '-DCMAKE_EXPORT_COMPILE_COMMANDS=OFF'
$overlay = 'prj_fake.conf'
if ($Daxiong) { $overlay = 'prj_fake.conf;prj_sd.conf' }
$westArgs += "-DOVERLAY_CONFIG=$overlay"

Write-Host "[fake-build] board = $BOARD" -ForegroundColor Magenta

& $NRFUTIL toolchain-manager launch --toolchain-path $TOOLCHAIN --chdir $CC -- west @westArgs
if ($LASTEXITCODE -ne 0) { throw "build failed: $LASTEXITCODE" }

$uf2 = Join-Path $WORK_DIR 'SlimeVR-Tracker-nRF\zephyr\zephyr.uf2'
if (-not (Test-Path $uf2)) { throw "没有找到构建产物: $uf2" }
$fakeName = if ($Daxiong) { 'fake-daxiong.uf2' } else { 'fake.uf2' }
Copy-Item -LiteralPath $uf2 -Destination (Join-Path $OUT_DIR $fakeName) -Force

Write-Host ''
Write-Host "[fake-build] 完成：build\$fakeName  (排障假数据固件)" -ForegroundColor Green
if ($Daxiong) { Write-Host "[fake-build] 注意：Daxiong 布局，只能刷到 DXNICEBOOT 等带 SoftDevice 的板子" -ForegroundColor Yellow }
exit 0