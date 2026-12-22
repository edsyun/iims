#!/bin/sh
# iims-agent.sh —— IIMS 主机上报 agent（版本 1）
#
# 由服务端渲染的安装器落盘到 /usr/local/bin/，每分钟由 systemd timer 或 cron 触发一次。
# 一次运行 = 一次心跳（问服务端"现在采吗"）+（需要时）采集并回传原始输出。
#
# 三条硬约束（改动前先读，tests/test_server_agent_scripts.py 钉着前两条）：
# 1. 令牌**不 export**：用 sed 读成普通 shell 变量，被采集的命令看不到它；
# 2. 令牌与上报正文**都不进 argv**（`ps` 能看到命令行）：令牌走 curl 的 0600 配置文件
#    （`curl -K`），正文走 `data-binary = "@文件"`；配置目录 0700、配置 0600；
# 3. **永远 exit 0**：cron 下非 0 退出会天天发邮件，而失败原因已经写进 syslog。
#
# 依赖：POSIX sh + curl + base64 + awk/sed + logger（都是基础系统自带；不依赖 python/jq）。

set -u
umask 077

CONF=${IIMS_AGENT_CONF:-/etc/iims-agent/agent.conf}
AGENT_VERSION=1
LOG_TAG=iims-agent
CMD_TIMEOUT=${IIMS_AGENT_CMD_TIMEOUT:-10}

log() { logger -t "$LOG_TAG" "$*" 2>/dev/null || echo "$LOG_TAG: $*" >&2; }

if [ "${1:-}" = "--uninstall" ]; then
  systemctl disable --now iims-agent.timer >/dev/null 2>&1 || true
  rm -f /etc/systemd/system/iims-agent.service /etc/systemd/system/iims-agent.timer \
        /etc/cron.d/iims-agent
  systemctl daemon-reload >/dev/null 2>&1 || true
  rm -rf /etc/iims-agent
  log "已卸载（脚本 /usr/local/bin/iims-agent.sh 保留，可手动删除）"
  exit 0
fi

if [ ! -r "$CONF" ]; then
  log "配置不可读：$CONF（请重新运行服务端给出的安装命令）"
  exit 0
fi

# **不 export**：只在本进程内可见（第 1 条硬约束）
IIMS_SERVER=$(sed -n 's/^IIMS_SERVER=//p' "$CONF" | head -n 1)
IIMS_TOKEN=$(sed -n 's/^IIMS_TOKEN=//p' "$CONF" | head -n 1)
IIMS_CACERT=$(sed -n 's/^IIMS_CACERT=//p' "$CONF" | head -n 1)
if [ -z "$IIMS_SERVER" ] || [ -z "$IIMS_TOKEN" ]; then
  log "配置缺少 IIMS_SERVER 或 IIMS_TOKEN：$CONF"
  exit 0
fi
if ! command -v curl >/dev/null 2>&1; then
  log "未安装 curl（本 agent 需要 curl）：yum install -y curl"
  exit 0
fi

TMPD=$(mktemp -d 2>/dev/null) || { log "无法创建临时目录"; exit 0; }
trap 'rm -rf "$TMPD"' EXIT INT TERM

# 写一个 0600 的 curl 配置文件：令牌与正文都在里面，**不进 argv**（第 2 条硬约束）
# $1 = 请求体文件
curl_cfg() {
  CFG="$TMPD/curl.cfg"
  {
    printf 'header = "Authorization: Bearer %s"\n' "$IIMS_TOKEN"
    printf 'header = "Content-Type: text/plain; charset=utf-8"\n'
    printf 'data-binary = "@%s"\n' "$1"
    printf 'max-time = 20\n'
    printf 'silent\nshow-error\n'
    if [ -n "$IIMS_CACERT" ]; then
      printf 'cacert = "%s"\n' "$IIMS_CACERT"
    fi
  } > "$CFG"
  chmod 600 "$CFG"
}

# $1 = 路径；$2 = 请求体文件；$3 = 响应体文件；回显 HTTP 状态码
http_post() {
  curl_cfg "$2"
  curl -K "$TMPD/curl.cfg" -o "$3" -w '%{http_code}' "$IIMS_SERVER$1" || echo 000
}

# ---- 1. 心跳 ----
{
  printf 'agent_version\t%s\n' "$AGENT_VERSION"
  printf 'hostname\t%s\n' "$(hostname 2>/dev/null | base64 | tr -d '\n')"
  printf 'host_time\t%s\n' "$(date -Is 2>/dev/null || date)"
} > "$TMPD/hb.req"

CODE=$(http_post /api/agent/heartbeat "$TMPD/hb.req" "$TMPD/hb.res")
if [ "$CODE" != "200" ]; then
  log "心跳失败（HTTP $CODE）：$(head -c 200 "$TMPD/hb.res" 2>/dev/null)"
  exit 0
fi

COLLECT=$(awk -F'\t' '$1=="COLLECT"{print $2}' "$TMPD/hb.res")
if [ "$COLLECT" != "yes" ]; then
  REASON=$(awk -F'\t' '$1=="REASON"{print $2}' "$TMPD/hb.res")
  # `no_request` 是常态（每分钟心跳、一天只采一次），不写日志免得刷屏
  [ "$REASON" = "no_request" ] || log "本轮不采集：$REASON"
  exit 0
fi

REQUEST_ID=$(awk -F'\t' '$1=="REQUEST_ID"{print $2}' "$TMPD/hb.res")
if [ -z "$REQUEST_ID" ]; then
  log "心跳响应缺少 REQUEST_ID（服务端与 agent 版本不匹配？）"
  exit 0
fi

# ---- 2. 采集（命令清单由服务端下发；本脚本对指标语义一无所知）----
{
  printf 'REQUEST_ID\t%s\n' "$REQUEST_ID"
  printf 'AGENT_VERSION\t%s\n' "$AGENT_VERSION"
  awk -F'\t' '$1=="METRIC"{print $2 "\t" $3}' "$TMPD/hb.res" |
  while IFS='	' read -r NAME CMD_B64; do
    [ -n "$NAME" ] || continue
    CMD=$(printf '%s' "$CMD_B64" | base64 -d 2>/dev/null)
    if command -v timeout >/dev/null 2>&1; then
      timeout "$CMD_TIMEOUT" sh -c "$CMD" > "$TMPD/out" 2> "$TMPD/err" < /dev/null
      RC=$?
    else
      sh -c "$CMD" > "$TMPD/out" 2> "$TMPD/err" < /dev/null
      RC=$?
    fi
    OUT_B64=$(base64 < "$TMPD/out" | tr -d '\n')
    ERR_B64=$(base64 < "$TMPD/err" | tr -d '\n')
    printf 'RESULT\t%s\t%s\t%s\t%s\n' "$NAME" "$RC" "$OUT_B64" "$ERR_B64"
  done
} > "$TMPD/report.req"

# ---- 3. 回传 ----
CODE=$(http_post /api/agent/metrics "$TMPD/report.req" "$TMPD/rp.res")
if [ "$CODE" = "200" ]; then
  log "上报完成：$(tr '\n' ' ' < "$TMPD/rp.res" | head -c 200)"
else
  log "上报失败（HTTP $CODE）：$(head -c 200 "$TMPD/rp.res" 2>/dev/null)"
fi
exit 0
