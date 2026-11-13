//go:build darwin

package main

import (
	"os/exec"
	"runtime"
	"strings"
)

// platformLocalSignals 在 macOS 上只采集系统版本与架构：macOS 没有 IE / Schannel 那样的
// TLS 注册表开关，结论由 interpretLocalTLS 按平台给出「不适用」，不臆造启用/禁用状态。
func platformLocalSignals() localSignals {
	s := localSignals{
		OSName:   "macOS",
		Arch:     runtime.GOARCH,
		Platform: "darwin",
	}
	if out, err := exec.Command("sw_vers", "-productVersion").Output(); err == nil {
		s.OSVersion = strings.TrimSpace(string(out))
	}
	return s
}
