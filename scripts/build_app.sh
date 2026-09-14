#!/usr/bin/env bash
# 构建 macOS .app 应用包（Nuitka）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-.venv/bin/python}"
APP_NAME="智能巡检管理系统"
BUNDLE_ID="com.iims.inspection"
VERSION="0.1.0"

rm -rf dist build

# 这些包在静态分析里可能看不到（驱动是延迟导入、cryptography 带 Rust 扩展），需显式携带：
#   pymysql / redis   —— 数据库驱动在 db_checkers 内延迟导入
#   cryptography      —— 配置包口令加密（含 _rust.abi3.so 扩展模块）
DB_ARGS=(--include-package=pymysql --include-package=redis --include-package=cryptography)

# 应用图标（缺失时自动跳过，不阻塞构建）；由 assets/make_icon.py 生成
ICON_ARGS=()
if [[ -f assets/app.icns ]]; then
  ICON_ARGS=(--macos-app-icon=assets/app.icns)
else
  echo "提示：未找到 assets/app.icns，本次构建不带图标（可运行 .venv/bin/python assets/make_icon.py 生成）" >&2
fi

"$PYTHON" -m nuitka \
  --mode=app-dist \
  --enable-plugin=pyside6 \
  --macos-app-name="$APP_NAME" \
  --macos-app-version="$VERSION" \
  --output-dir=dist \
  "${ICON_ARGS[@]}" \
  "${DB_ARGS[@]}" \
  --assume-yes-for-downloads \
  --remove-output \
  iims/main.py

# Nuitka 以入口文件名命名产物（main.app），此处改为应用显示名
mv "dist/main.app" "dist/$APP_NAME.app"
rmdir dist/main.dist 2>/dev/null || true  # app-dist 模式遗留的空目录

# Nuitka 由中文应用名推导出的 CFBundleIdentifier 非反向域名，显式修正为 ASCII 标识
PLIST="dist/$APP_NAME.app/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleIdentifier $BUNDLE_ID" "$PLIST"

# 改动 Info.plist 会使 Nuitka 的签名失效，重新做 ad-hoc 签名
codesign --force --deep --sign - "dist/$APP_NAME.app"

echo "已生成: dist/$APP_NAME.app"
