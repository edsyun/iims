#!/usr/bin/env bash
# 开源就绪门禁（2026-11-23）：按「暂不公开、按公开标准开发」策略，
# 在内部 develop 上持续校验「随时可拷出公开」的状态。CI 步骤见 .github/workflows/ci.yml。
# 已知豁免（不视为失败）：与 docs/assets/2026-11-23-public-exclusions.yml 的排除口径对齐；
# 公开分支生成时不携带的目录 / 文件（内部 CI、交接文档、deploy/kb、截图待核验区等）不参与本扫描。
set -euo pipefail
cd "$(dirname "$0")/.."

PASS=0; FAIL=0
ok()   { echo "✅ $1"; PASS=$((PASS+1)); }
bad()  { echo "❌ $1"; FAIL=$((FAIL+1)); }
skip() { echo "⚠️  $1（跳过）"; }

# 1. 许可证三件套
[ -f LICENSE ] && [ -f NOTICE ] && ok "LICENSE / NOTICE 就位" || bad "LICENSE / NOTICE 缺失"
grep -Eq 'license = ("Apache-2\.0"|\{text = "Apache-2\.0"\})' pyproject.toml \
  && ok "pyproject 许可证元数据" \
  || bad "pyproject 缺 license 元数据"

# 2. 敏感面扫描（公开保留区；宽口径）
PATTERNS='tcc-cloud|cdf-|dfrhn|dfr_db|dfr-|\b10\.(178|190|191|196|233)\.|中免|三亚|Fts-|possvc|posstore'
SCOPE=$(git ls-files -- '*.md' '*.py' '*.html' '*.json' '*.sql' '*.yml' '*.toml' '*.sh' '*.css' \
  ':(exclude)docs/_archive' ':(exclude)docker-compose.yml' \
  ':(exclude)docs/user-guide/user-manual/images' ':(exclude)docs/user-guide/assets' \
  ':(exclude).forgejo' ':(exclude).gitee' ':(exclude).aoci' ':(exclude).gitlab-ci.yml' \
  ':(exclude)docs/reference' ':(exclude)deploy/kb' ':(exclude)docs/dev/kb-index.md' \
  ':(exclude)scripts/check_opensource_gate.sh' ':(exclude)scripts/check_public_placeholders.py' \
  ':(exclude)scripts/tag_and_trigger_ci.sh' ':(exclude)docs/dev/ci-cd.md' \
  ':(exclude)docs/dev/release-tag-ci-guide.md' \
  ':(exclude)state.md' ':(exclude)时间线.md' ':(exclude)避坑.md')
# 过滤链末项：test_config 守护断言刻意携带客户域名以断言其缺席（not in t.url），不算残留
HITS=$(grep -nE "$PATTERNS" $SCOPE 2>/dev/null | grep -v "已撤销\|已移除\|已下线\|原 docs/\|not in t.url" || true)
[ -z "$HITS" ] && ok "公开保留区敏感面零残留（宽口径）" || { bad "敏感面残留："; echo "$HITS" | head -10; }

# 3. 文档链接
python3 scripts/check_doc_links.py >/dev/null 2>&1 && ok "文档链接零断链" || bad "文档存在断链（跑 python3 scripts/check_doc_links.py 看清单）"

# 3.1 公开发布配置不得依赖内部地址或未完成的联系方式
python3 scripts/check_public_placeholders.py >/dev/null 2>&1 \
  && ok "公开地址与占位符已清理" \
  || bad "公开区仍有内部地址或占位符"

# 4. 版本一致性
python3 scripts/check_version_consistency.py >/dev/null 2>&1 && ok "版本四处一致" || bad "版本不一致（跑 python3 scripts/check_version_consistency.py 看现值）"

# 5. ruff lint（未安装时跳过，CI 强制）
if command -v ruff >/dev/null 2>&1 || python3 -c "import ruff" 2>/dev/null; then
  (ruff check . 2>/dev/null || python3 -m ruff check .) >/dev/null 2>&1 && ok "ruff 全绿" || bad "ruff 有违规"
else
  skip "ruff 未安装"
fi

# 6. gitleaks（未安装时跳过，CI 强制）
if command -v gitleaks >/dev/null 2>&1; then
  gitleaks detect --no-git --redact -c .gitleaks.toml >/dev/null 2>&1 && ok "gitleaks 零发现" || bad "gitleaks 有发现（跑 gitleaks detect --no-git --redact -c .gitleaks.toml 看清单）"
else
  skip "gitleaks 未安装（CI 会强制执行）"
fi

echo "----"
echo "通过 $PASS / 失败 $FAIL / 跳过见上"
[ "$FAIL" -eq 0 ]
