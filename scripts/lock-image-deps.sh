#!/usr/bin/env bash
# 生成 Docker 两种架构共用的 Python 运行依赖锁。
set -euo pipefail

if [[ $# -gt 1 || ( $# -eq 1 && $1 != --upgrade ) ]]; then
    printf '用法：bash scripts/lock-image-deps.sh [--upgrade]\n' >&2
    exit 2
fi

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
lock_file=requirements-server.lock
lock_dir=$(mktemp -d)
trap 'rm -r -- "$lock_dir"' EXIT

# 禁止本机的额外索引、wheel 路径或依赖覆盖影响发布锁文件。
unset UV_INDEX UV_INDEX_URL UV_EXTRA_INDEX_URL UV_NO_INDEX UV_FIND_LINKS
unset UV_CONSTRAINT UV_OVERRIDE UV_EXCLUDE UV_BUILD_CONSTRAINT UV_CONFIG_FILE

for arch in x86_64 aarch64; do
    output="$lock_dir/$arch.lock"
    if [[ -f "$lock_file" ]]; then
        cp -- "$lock_file" "$output"
    fi
    uv --quiet --no-config pip compile pyproject.toml \
        --extra server \
        --python-version 3.14.2 \
        --python-platform "$arch-manylinux_2_28" \
        --no-python-downloads \
        --only-binary :all: \
        --default-index https://pypi.org/simple \
        --generate-hashes \
        --custom-compile-command 'bash scripts/lock-image-deps.sh' \
        --output-file "$output" "$@"
done

# 两端应得到相同版本和哈希集合，否则保留原锁，检查出现差异的依赖。
if ! cmp -s "$lock_dir/x86_64.lock" "$lock_dir/aarch64.lock"; then
    printf '两种架构的依赖锁不一致，请检查平台标记和 wheel 可用性。\n' >&2
    diff -u "$lock_dir/x86_64.lock" "$lock_dir/aarch64.lock" >&2 || true
    exit 1
fi

cp -- "$lock_dir/x86_64.lock" "$lock_file"
