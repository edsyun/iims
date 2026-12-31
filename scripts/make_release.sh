#!/usr/bin/env bash
# 生成生产发布包（tar.gz）
#
# 用法：
#   scripts/make_release.sh                          # 默认输出到 dist/
#   scripts/make_release.sh /tmp/release             # 指定输出目录
#
# 产出：iims-server-{版本号}.tar.gz
#   包含 Dockerfile、docker-compose.yml、docker-entrypoint.sh、
#   pyproject.toml、iims_server/（含 core）及所有随包资源。

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUTPUT_DIR="${1:-$ROOT/dist}"
mkdir -p "$OUTPUT_DIR"
# 后面会 cd 到临时目录打包，输出目录必须先转成绝对路径
OUTPUT_DIR="$(cd "$OUTPUT_DIR" && pwd)"

# 版本号从 iims_server/__init__.py 读取（唯一来源）
VERSION=$(python3 -c "from iims_server import __version__; print(__version__)")
RELEASE_NAME="iims-server-${VERSION}.tar.gz"
RELEASE_PATH="${OUTPUT_DIR}/${RELEASE_NAME}"

echo "========================================="
echo "IIMS 生产发布包生成"
echo "========================================="
echo "版本号 : ${VERSION}"
echo "输出目录: ${OUTPUT_DIR}"
echo "输出文件: ${RELEASE_PATH}"
echo ""

# 收集需要打包的文件
FILES=(
    "Dockerfile"
    "docker-compose.yml"
    "docker-entrypoint.sh"
    "pyproject.toml"
)

# 源码目录（完整树）
DIRS=(
    "iims_server"
)

# 构建临时目录
TMPDIR=$(mktemp -d "${ROOT}/release-tmp.XXXXXX")
trap 'rm -rf "$TMPDIR"' EXIT

echo "[1/3] 准备文件..."
for f in "${FILES[@]}"; do
    if [ -f "$ROOT/$f" ]; then
        cp "$ROOT/$f" "$TMPDIR/"
        echo "  ✓ $f"
    else
        echo "  ✗ 缺失: $f（跳过）"
    fi
done

for d in "${DIRS[@]}"; do
    if [ -d "$ROOT/$d" ]; then
        cp -a "$ROOT/$d" "$TMPDIR/"
        echo "  ✓ $d/"
    else
        echo "  ✗ 缺失: $d/（跳过）"
    fi
done

# 可选：生成构建信息（stamp）
if [ -f "$ROOT/scripts/stamp_build.py" ]; then
    echo ""
    echo "[2/3] 生成构建信息..."
    python3 "$ROOT/scripts/stamp_build.py" --clean 2>/dev/null || true
    python3 "$ROOT/scripts/stamp_build.py"
    # stamp 写在源码树，发布包用的是 TMPDIR 副本，必须显式带过去
    [ -f "$ROOT/iims_server/_buildinfo.py" ] && cp "$ROOT/iims_server/_buildinfo.py" "$TMPDIR/iims_server/"
    if [ -f "$TMPDIR/iims_server/_buildinfo.py" ]; then
        echo "  ✓ 构建信息已注入"
    else
        echo "  ⚠ 未生成 _buildinfo.py（版本号将显示三段）"
    fi
fi

echo ""
echo "[3/3] 打包..."
cd "$TMPDIR"
tar czf "$RELEASE_PATH" \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.DS_Store' \
    Dockerfile \
    docker-compose.yml \
    docker-entrypoint.sh \
    pyproject.toml \
    iims_server/

# 清理 stamp 文件（不入库）
[ -f "$TMPDIR/iims_server/_buildinfo.py" ] && python3 "$ROOT/scripts/stamp_build.py" --clean 2>/dev/null || true

echo ""
echo "========================================="
echo "发布包已生成: ${RELEASE_PATH}"
echo "文件大小: $(du -h "$RELEASE_PATH" | cut -f1)"
echo "========================================="
