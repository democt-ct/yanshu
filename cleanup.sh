#!/bin/bash
# 项目清理脚本 - 删除临时文件和缓存

echo "🧹 开始清理项目..."

# 1. 删除大文件和备份
echo "📦 删除数据库备份和日志..."
rm -f lab_backup.dump
rm -f uvicorn_local.log
rm -f tmp88n7c6ms tmpi3y9nel4

# 2. 删除测试临时目录
echo "🧪 删除测试临时目录..."
rm -rf .pytest_deploy_20260809_a7f3
rm -rf .pytest_deploy_20260809_c9d5
rm -rf .pwtest
rm -rf .pw-tmp
rm -rf .migration_stage

# 3. 删除工具缓存
echo "💾 删除工具缓存..."
rm -rf .reasonix
rm -rf data-gym-cache
rm -rf .ruff_cache
rm -rf .pytest_cache

# 4. 删除临时脚本
echo "📝 删除临时脚本..."
rm -f batch_upload.py
rm -f start.bat
rm -f restart_docker.bat
rm -f tunnel.bat
rm -f tunnel-cf.bat
rm -f app/test_recommendation_trace.py

# 5. 整理文档（移动到 docs/）
echo "📄 整理文档..."
if [ -f "阿里云服务器SSH连接与部署说明.md" ]; then
    mv 阿里云服务器SSH连接与部署说明.md docs/部署说明-阿里云.md
fi
if [ -f "新电脑SSH连接指南.md" ]; then
    mv 新电脑SSH连接指南.md docs/SSH连接指南.md
fi
if [ -f "实验室系统_vs_OpenClaw.md" ]; then
    mv 实验室系统_vs_OpenClaw.md docs/
fi

# 6. 清理 Python 缓存
echo "🐍 清理 Python 缓存..."
find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null
find . -type f -name "*.pyc" -delete 2>/dev/null
find . -type f -name "*.pyo" -delete 2>/dev/null

echo "✅ 清理完成！"
echo ""
echo "📊 清理后的磁盘使用："
du -sh .

echo ""
echo "⚠️  请手动检查以下未追踪文件："
git status --short
