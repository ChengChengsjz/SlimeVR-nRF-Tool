param(
    [Parameter(Mandatory = $true)]
    [string]$RepoDir,
    [Parameter(Mandatory = $true)]
    [string]$PatchDir
)

# 对指定仓库按文件名顺序应用补丁：
#  - 能干净应用        → 应用
#  - 已经打过（反向可）→ 跳过并提示
#  - 无法应用          → 直接抛错（避免静默编出未打补丁的固件）
#
# 注意：原生命令的 stderr 在 ErrorActionPreference=Stop 下会变成异常，
# 这里故意用 Continue，靠 $LASTEXITCODE 判断结果。
$ErrorActionPreference = 'Continue'

if (-not (Test-Path $PatchDir)) {
    Write-Host "[patch] 没有补丁目录: $PatchDir" -ForegroundColor DarkGray
    return
}

$patches = Get-ChildItem $PatchDir -Filter '*.patch' -ErrorAction SilentlyContinue | Sort-Object Name
if (-not $patches) {
    Write-Host "[patch] 补丁目录为空: $PatchDir" -ForegroundColor DarkGray
    return
}

foreach ($p in $patches) {
    $checkOut = (& git -C $RepoDir apply --check $p.FullName 2>&1 | Out-String)
    $checkExit = $LASTEXITCODE

    if ($checkExit -eq 0) {
        $applyOut = (& git -C $RepoDir apply $p.FullName 2>&1 | Out-String)
        if ($LASTEXITCODE -ne 0) {
            throw "补丁应用失败: $($p.Name)`n$applyOut"
        }
        Write-Host "[patch] 已应用 $($p.Name)" -ForegroundColor Green
        continue
    }

    # 反向能应用 → 说明这个补丁已经在工作区里了
    $revOut = (& git -C $RepoDir apply --reverse --check $p.FullName 2>&1 | Out-String)
    if ($LASTEXITCODE -eq 0) {
        Write-Host "[patch] 已存在，跳过 $($p.Name)" -ForegroundColor DarkGray
        continue
    }

    throw ("补丁无法应用: {0}`n" +
        "官方代码可能已经改动，需要更新这个补丁（或把仓库重置到已知可用的提交）。`n" +
        "git apply --check 输出:`n{1}") -f $p.Name, $checkOut.Trim()
}