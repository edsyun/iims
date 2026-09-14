#!/usr/bin/env bash
# 构建 Linux 独立可执行文件（Nuitka）
#
# 重要：Nuitka 不支持交叉编译。要得到能在 Linux 上运行的可执行文件，必须在
#       Linux 机器（或 Linux 容器 / CI）上执行本脚本；在 macOS / Windows 上
#       执行只会得到对应平台的可执行文件。
#
# 前置条件：
#   1) Linux 环境已安装 Python 3.11+
#   2) 已安装依赖：pip install -e '.[desktop,build]'
#      （PySide6 在 desktop extra 里；只装 .[build] 会让 GUI 目标缺少 Qt）
#   3) 有可用的 C 编译器（gcc / clang）与 patchelf（onefile 模式需要）
#
# 用法：
#   scripts/build_app_linux.sh                     # 默认构建命令行版本（单文件）
#   BUILD_TARGET=gui scripts/build_app_linux.sh    # 构建图形界面版本
#   BUILD_TARGET=both scripts/build_app_linux.sh   # 同时构建命令行与图形界面
#
# 可选环境变量：
#   PYTHON        指定 Python 解释器，默认 .venv/bin/python
#   BUILD_TARGET  构建目标：cli / gui / both，默认 cli
#   BUILD_MODE    打包模式：onefile（默认，单文件）/ standalone（目录）
#
# 产物说明（构建完成后位于 dist/）：
#   onefile   ：dist/iims（命令行）、dist/iims-gui（图形界面）
#   standalone：dist/iims.dist/iims、dist/iims-gui.dist/iims-gui
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-.venv/bin/python}"
CLI_NAME="iims"
GUI_NAME="iims-gui"

# 版本号唯一来源：iims/__init__.py（规则 x.x.x.buildid）；stamp 必须早于 Nuitka
eval "$("$PYTHON" scripts/stamp_build.py --shell-vars)"
echo "版本：${FULL_VERSION}"
BUILD_TARGET="${BUILD_TARGET:-cli}"
BUILD_MODE="${BUILD_MODE:-onefile}"

# Nuitka 会把「入口文件」按 __main__ 编译，因此入口脚本必须使用绝对导入，
# 否则运行时会报 ImportError: attempted relative import with no known parent
# package（iims/cli.py 与 iims/main.py 均已使用绝对导入）。
CLI_ENTRY="iims/cli.py"
GUI_ENTRY="iims/main.py"

# requests 通过 certifi 定位 CA 根证书，需随包携带 certifi/cacert.pem
CERTIFI_ARGS=(--include-package=certifi --include-package-data=certifi)

# 这些包在静态分析里可能看不到（驱动是延迟导入、cryptography 带 Rust 扩展），需显式携带：
#   pymysql / redis   —— 数据库驱动在 db_checkers 内延迟导入
#   cryptography      —— 配置包口令加密（含 _rust.abi3.so 扩展模块）
DB_ARGS=(--include-package=pymysql --include-package=redis --include-package=cryptography)

# Linux 图标仅在 onefile 模式下嵌入；缺失时自动跳过
ICON_ARGS=()
if [[ -f assets/app.png ]]; then
  ICON_ARGS=(--linux-icon=assets/app.png)
fi

rm -rf dist build

build_cli() {
  echo "==> 构建命令行版本（${BUILD_MODE}）：dist/${CLI_NAME}"
  "$PYTHON" -m nuitka \
    --mode="$BUILD_MODE" \
    --output-dir=dist \
    --output-filename="$CLI_NAME" \
    "${CERTIFI_ARGS[@]}" \
    "${DB_ARGS[@]}" \
    --assume-yes-for-downloads \
    --remove-output \
    "$CLI_ENTRY"
}

build_gui() {
  echo "==> 构建图形界面版本（${BUILD_MODE}）：dist/${GUI_NAME}"
  "$PYTHON" -m nuitka \
    --mode="$BUILD_MODE" \
    --enable-plugin=pyside6 \
    --output-dir=dist \
    --output-filename="$GUI_NAME" \
    "${ICON_ARGS[@]}" \
    "${CERTIFI_ARGS[@]}" \
    "${DB_ARGS[@]}" \
    --assume-yes-for-downloads \
    --remove-output \
    "$GUI_ENTRY"
}

case "$BUILD_TARGET" in
  cli)  build_cli ;;
  gui)  build_gui ;;
  both) build_cli; build_gui ;;
  *)    echo "BUILD_TARGET 取值非法：${BUILD_TARGET}（应为 cli / gui / both）" >&2; exit 2 ;;
esac

echo
echo "构建完成（版本 ${FULL_VERSION}），产物位于 dist/："
if [[ "${BUILD_MODE}" == "onefile" ]]; then
  if [[ "${BUILD_TARGET}" != "gui" ]]; then
    echo "  命令行：./dist/${CLI_NAME} --help"
  fi
  if [[ "${BUILD_TARGET}" != "cli" ]]; then
    echo "  图形界面：./dist/${GUI_NAME}"
  fi
else
  if [[ "${BUILD_TARGET}" != "gui" ]]; then
    echo "  命令行：./dist/${CLI_NAME}.dist/${CLI_NAME} --help"
  fi
  if [[ "${BUILD_TARGET}" != "cli" ]]; then
    echo "  图形界面：./dist/${GUI_NAME}.dist/${GUI_NAME}"
  fi
fi
