//go:build !windows && !darwin

package main

import "runtime"

// 其它平台（Linux 开发机）没有 Windows 注册表，也没有 macOS 的系统栈默认口径，
// 明确标为「无法判定」而不是给出假结论。
func platformLocalSignals() localSignals {
	return localSignals{
		OSName:      runtime.GOOS,
		Arch:        runtime.GOARCH,
		Platform:    runtime.GOOS,
		RegistryErr: "当前平台没有 Windows 注册表 / macOS 系统栈口径（本工具面向 Windows 7 与 macOS）",
	}
}
