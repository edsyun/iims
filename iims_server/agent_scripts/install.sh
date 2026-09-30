#!/bin/sh
# IIMS 主机上报 agent 安装器。
#
# 由服务端按主机渲染后经 `curl … | sudo sh` 执行：__IIMS_SERVER__ / __IIMS_TOKEN__ /
# __IIMS_AGENT_B64__ 三个占位符已经在服务端替换完毕（令牌走请求头，不进 URL）。
set -eu

SERVER='__IIMS_SERVER__'
# 令牌可从请求头取（原有路径），也可从环境变量 `IIMS_AGENT_TOKEN` 覆盖。
# 安装命令拆成两行后，token 走环境变量就不需要在 curl 的 `-H` 里拼长串了。
TOKEN="${IIMS_AGENT_TOKEN:-'__IIMS_TOKEN__'}"
AGENT_B64='__IIMS_AGENT_B64__'
CONF_DIR=/etc/iims-agent
AGENT=/usr/local/bin/iims-agent.sh

if [ "$(id -u)" != "0" ]; then
  echo "请用 root 执行：curl … | sudo sh" >&2
  exit 1
fi
if ! command -v curl >/dev/null 2>&1; then
  echo "未安装 curl，请先安装：yum install -y curl" >&2
  exit 1
fi

umask 077
mkdir -p "$CONF_DIR"
chmod 700 "$CONF_DIR"
# 令牌落 0600 的配置文件（**不进 shell history 之外的地方**；history 里的那份
# 可以用服务端页面上的「重新生成」一键作废）
printf 'IIMS_SERVER=%s\nIIMS_TOKEN=%s\n' "$SERVER" "$TOKEN" > "$CONF_DIR/agent.conf"
chmod 600 "$CONF_DIR/agent.conf"

# agent 脚本正文用 base64 传：base64 字母表里没有引号/反斜杠/换行，
# 塞进单引号里对任何内容都安全（嵌套 heredoc 则要赌"正文里不出现结束标记"）
printf '%s' "$AGENT_B64" | base64 -d > "$AGENT"
chmod 755 "$AGENT"

if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  cat > /etc/systemd/system/iims-agent.service <<'EOF'
[Unit]
Description=IIMS 主机上报 agent（每分钟一次：心跳 + 按需采集）

[Service]
Type=oneshot
ExecStart=/usr/local/bin/iims-agent.sh
EOF
  cat > /etc/systemd/system/iims-agent.timer <<'EOF'
[Unit]
Description=每分钟触发 IIMS 主机上报 agent

[Timer]
OnCalendar=*:0/1
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF
  systemctl daemon-reload
  systemctl enable --now iims-agent.timer >/dev/null 2>&1 || true
  echo "已安装定时器：systemctl status iims-agent.timer"
else
  printf '* * * * * root /usr/local/bin/iims-agent.sh >/dev/null 2>&1\n' > /etc/cron.d/iims-agent
  chmod 644 /etc/cron.d/iims-agent
  echo "已安装 cron 任务：/etc/cron.d/iims-agent"
fi

echo "正在自检（一次心跳，约几秒）…"
"$AGENT" || true
echo "安装完成。卸载：sudo $AGENT --uninstall"
