# 项目清理脚本 - Windows PowerShell 版本
Write-Host "🧹 开始清理项目..." -ForegroundColor Cyan

# Level 1: 删除临时文件和备份
Write-Host "`n📦 Level 1: 删除临时文件..." -ForegroundColor Yellow
$filesToRemove = @(
    "lab_backup.dump",
    "tmp88n7c6ms",
    "tmpi3y9nel4",
    "uvicorn_local.log",
    "app\test_recommendation_trace.py",
    "batch_upload.py",
    "tunnel.bat",
    "tunnel-cf.bat"
)

$removedSize = 0
foreach ($file in $filesToRemove) {
    if (Test-Path $file) {
        $size = (Get-Item $file).Length
        Remove-Item $file -Force
        $removedSize += $size
        Write-Host "  ✓ 删除: $file" -ForegroundColor Green
    }
}

# Level 2: 清理缓存
Write-Host "`n💾 Level 2: 清理缓存..." -ForegroundColor Yellow
$cacheDirs = @(".ruff_cache", ".pytest_cache", ".reasonix", "data-gym-cache")
foreach ($dir in $cacheDirs) {
    if (Test-Path $dir) {
        $size = (Get-ChildItem $dir -Recurse | Measure-Object -Property Length -Sum).Sum
        Remove-Item $dir -Recurse -Force
        $removedSize += $size
        Write-Host "  ✓ 删除: $dir" -ForegroundColor Green
    }
}

# Level 3: 整理文档
Write-Host "`n📄 Level 3: 整理文档..." -ForegroundColor Yellow
$docMoves = @{
    "阿里云服务器SSH连接与部署说明.md" = "docs\部署说明-阿里云.md"
    "新电脑SSH连接指南.md" = "docs\SSH连接指南.md"
    "实验室系统_vs_OpenClaw.md" = "docs\实验室系统_vs_OpenClaw.md"
}

foreach ($src in $docMoves.Keys) {
    if (Test-Path $src) {
        $dst = $docMoves[$src]
        Move-Item $src $dst -Force
        Write-Host "  ✓ 移动: $src -> $dst" -ForegroundColor Green
    }
}

# 删除空的 superpowers 目录
if (Test-Path "docs\superpowers") {
    Remove-Item "docs\superpowers" -Recurse -Force
    Write-Host "  ✓ 删除: docs\superpowers" -ForegroundColor Green
}

# 清理权限问题的 pytest 目录
Write-Host "`n🧪 清理测试临时目录..." -ForegroundColor Yellow
$pytestDirs = Get-ChildItem -Directory -Filter ".pytest_deploy_*" -ErrorAction SilentlyContinue
foreach ($dir in $pytestDirs) {
    try {
        Remove-Item $dir.FullName -Recurse -Force -ErrorAction Stop
        Write-Host "  ✓ 删除: $($dir.Name)" -ForegroundColor Green
    } catch {
        Write-Host "  ⚠ 无法删除: $($dir.Name) (权限问题)" -ForegroundColor Red
    }
}

# 清理其他空临时目录
$emptyDirs = @(".pwtest", ".pw-tmp", ".migration_stage")
foreach ($dir in $emptyDirs) {
    if (Test-Path $dir) {
        Remove-Item $dir -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "  ✓ 删除: $dir" -ForegroundColor Green
    }
}

Write-Host "`n✅ 清理完成！" -ForegroundColor Green
Write-Host "📊 节省空间: $([math]::Round($removedSize/1MB, 2)) MB" -ForegroundColor Cyan

Write-Host "`n⚠️  可选清理（需手动执行）：" -ForegroundColor Yellow
if (Test-Path ".playwright-browsers") {
    $pwSize = (Get-ChildItem ".playwright-browsers" -Recurse | Measure-Object -Property Length -Sum).Sum
    Write-Host "  - .playwright-browsers (547MB): 如果不跑 E2E 测试可删除" -ForegroundColor Gray
    Write-Host "    命令: Remove-Item .playwright-browsers -Recurse -Force" -ForegroundColor Gray
}

Write-Host "`n📋 Git 未追踪文件：" -ForegroundColor Yellow
git status --short
