#!/usr/bin/env bash
# 构建单文件二进制：
#   Windows 7 SP1 x64（必须用 Go 1.20，最后一个官方支持 Win7 的版本，PE 子系统 6.1）
#   macOS（arm64 / amd64，另出通用二进制）
#
# 用法：
#   GO=/path/to/go1.20/bin/go ./build.sh          # 全部构建（默认）
#   ./build.sh windows                            # 只构建 Windows exe
#   ./build.sh darwin                             # 只构建 macOS 两个架构 + 通用二进制
set -euo pipefail
cd "$(dirname "$0")"

TARGET="${1:-all}"
GO_BIN="${GO:-go}"
VERSION="$(tr -d '[:space:]' < VERSION)"
mkdir -p dist

sha256() {
    if command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" > "$1.sha256"
    else
        sha256sum "$1" > "$1.sha256"
    fi
}

# Win7 只能跑 Go 1.20 构建的 exe；更高版本会提升 PE 子系统版本，Win7 直接拒绝加载。
require_go120() {
    local ver
    ver="$("$GO_BIN" version 2>/dev/null || echo unknown)"
    case "$ver" in
        *go1.20*) ;;
        *)
            echo "警告：当前编译器为 ${ver}，不是 Go 1.20，Windows 产物可能无法在 Win7 运行。" >&2
            echo "      可设置 GO=/path/to/go1.20/bin/go 后再执行。" >&2
            ;;
    esac
}

# GOARCH=amd64 → dist/netcheck.exe（x64，历史分发名不变）；GOARCH=386 → dist/netcheck-windows-386.exe（32 位 Win7）。
# Go 的 windows/386 产物同为纯静态 PE，Win7 SP1 x86 可直接运行。
build_windows_arch() {
    local arch="$1" out="$2"
    # 不使用 UPX：压缩后的 exe 常被杀软误报。
    GOOS=windows GOARCH="$arch" CGO_ENABLED=0 "$GO_BIN" build \
        -trimpath -buildvcs=false \
        -ldflags "-s -w -X main.version=${VERSION}" \
        -o "dist/${out}" .
    sha256 "dist/${out}"
    echo "完成：dist/${out}（v${VERSION}，Win7 ${arch}）"
}

build_windows() {
    require_go120
    build_windows_arch amd64 netcheck.exe
    build_windows_arch 386 netcheck-windows-386.exe
}

build_darwin() {
    for arch in arm64 amd64; do
        GOOS=darwin GOARCH="$arch" CGO_ENABLED=0 "$GO_BIN" build \
            -trimpath -buildvcs=false \
            -ldflags "-s -w -X main.version=${VERSION}" \
            -o "dist/netcheck-darwin-${arch}" .
        sha256 "dist/netcheck-darwin-${arch}"
    done

    if command -v lipo >/dev/null 2>&1; then
        lipo -create dist/netcheck-darwin-arm64 dist/netcheck-darwin-amd64 -output dist/netcheck-macos
        # arm64 要求至少有 ad-hoc 签名；lipo 合并后重签一次，避免“已损坏”提示。
        if command -v codesign >/dev/null 2>&1; then
            codesign --force --sign - dist/netcheck-macos >/dev/null 2>&1 || true
            codesign --force --sign - dist/netcheck-darwin-arm64 >/dev/null 2>&1 || true
        fi
        sha256 dist/netcheck-macos
        echo "完成：dist/netcheck-macos（v${VERSION}，通用二进制）"
    else
        echo "提示：未找到 lipo，跳过通用二进制；dist/netcheck-darwin-arm64 与 dist/netcheck-darwin-amd64 仍可直接用。" >&2
    fi
}

case "$TARGET" in
    all) build_windows && build_darwin ;;
    windows|win) build_windows ;;
    darwin|mac|macos) build_darwin ;;
    *)
        echo "用法：./build.sh [all|windows|darwin]" >&2
        exit 2
        ;;
esac

echo
ls -l dist/
cat dist/*.sha256 2>/dev/null || true
