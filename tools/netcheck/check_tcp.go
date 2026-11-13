package main

import (
	"errors"
	"net"
	"strconv"
	"strings"
	"syscall"
	"time"
)

func checkTCP(t Target, timeout time.Duration, retry int) Layer {
	l := Layer{Attempted: true}
	addr := net.JoinHostPort(t.Host, strconv.Itoa(t.Port))
	start := time.Now()

	var lastErr error
	for attempt := 0; attempt <= retry; attempt++ {
		conn, err := net.DialTimeout("tcp4", addr, timeout)
		if err == nil {
			conn.Close()
			l.OK = true
			l.Elapsed = time.Since(start)
			l.Detail = "连接 " + durationText(l.Elapsed)
			return l
		}
		lastErr = err
		if attempt < retry {
			time.Sleep(200 * time.Millisecond)
		}
	}

	l.Elapsed = time.Since(start)
	l.Reason, l.Detail = classifyTCPError(lastErr, timeout)
	return l
}

// classifyTCPError 把超时、拒绝和其它错误分开，避免现场把防火墙问题误判成服务未启动。
func classifyTCPError(err error, timeout time.Duration) (string, string) {
	if err == nil {
		return ReasonTCPError, "连接失败"
	}
	var ne net.Error
	if errors.As(err, &ne) && ne.Timeout() {
		return ReasonTCPTimeout, "连接超时（" + durationText(timeout) + "）"
	}
	if errors.Is(err, syscall.ECONNREFUSED) || strings.Contains(strings.ToLower(err.Error()), "refused") {
		return ReasonTCPRefused, "对端返回 RST（端口未监听）"
	}
	return ReasonTCPError, "连接失败：" + errText(err)
}
