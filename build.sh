#!/bin/bash
# ============================================================
# fnMonitor 构建脚本 (Linux / 飞牛 OS)
# 用法: bash build.sh
# 前提: 飞牛 OS 已预置 fnpack（可直接使用），需要 python3
# 产物: fnmonitor-<版本>-x86.fpk 与 fnmonitor-<版本>-arm.fpk
# ============================================================
set -e
cd "$(dirname "$0")"

echo "[1/5] 从 ui-src 重建前端..."
# app/www/index.html 是 ui-src 的生成产物，直接改它会导致 CI 的
# 「index.html 与 ui-src 不一致」检查失败；打包前强制重建，避免产物漂移。
sh tools/build_ui.sh

echo "[2/5] 生成应用图标..."
python3 make_icon.py

# 清理 Python 字节码缓存：fnpack 会打包 app/ 下全部文件，__pycache__ 一旦残留（本地跑过服务/测试）就会混入 fpk
find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true

echo "[3/5] 检查 fnpack..."
if [ -x ./fnpack ]; then
    FNPACK=./fnpack
elif command -v fnpack >/dev/null 2>&1; then
    FNPACK=fnpack
else
    echo "错误：未找到 fnpack 命令。"
    echo "  飞牛 OS 预置了 fnpack，若提示找不到，请确认 PATH 包含 /usr/local/bin"
    echo "  或在本地下载 fnpack-1.2.1-linux-amd64 并放入 /usr/local/bin"
    exit 1
fi

echo "[4/5] 读取 manifest 版本号..."
VERSION=$(sed -n 's/^version=//p' manifest | head -1 | tr -d '[:space:]')
if [ -z "$VERSION" ]; then
    echo "错误：无法从 manifest 解析 version"
    exit 1
fi
echo "版本号: $VERSION"

# 无论成功与否，结束后恢复源 manifest
trap 'cp -f "$TMP_MANIFEST" manifest 2>/dev/null || true' EXIT
TMP_MANIFEST=$(mktemp)
cp manifest "$TMP_MANIFEST"

# fnpack 的输出文件名取自 manifest 的 appname（当前是 fnmonitor.appstore.fpk），
# 不能硬编码成 fnmonitor.fpk：改过 appname 后 mv 会找不到文件，set -e 下直接中断打包。
APPNAME=$(sed -n 's/^appname=//p' "$TMP_MANIFEST" | head -1 | tr -d '[:space:]')
if [ -z "$APPNAME" ]; then
    echo "错误：无法从 manifest 解析 appname"
    exit 1
fi

echo "[5/5] 分别打包 x86 / arm ..."
for plat in x86 arm; do
    sed "s/^platform=.*/platform=$plat/" "$TMP_MANIFEST" > manifest
    "$FNPACK" build
    mv -f "$APPNAME.fpk" "fnmonitor-$VERSION-$plat.fpk"
    echo "  -> fnmonitor-$VERSION-$plat.fpk"
done

echo ""
echo "打包完成！"
echo "  fnmonitor-$VERSION-x86.fpk （x86 机型）"
echo "  fnmonitor-$VERSION-arm.fpk （arm64 机型）"
echo "将对应架构的 .fpk 拷贝到飞牛 OS，在 应用中心 -> 手动安装 中安装。"
