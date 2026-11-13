package main

import (
	"fmt"
	"strings"
)

// secureProtocolsTLS12 是 IE「Internet 选项 → 高级 → 使用 TLS 1.2」对应的位。
// HKCU\...\Internet Settings\SecureProtocols 与 WinHTTP 的 DefaultSecureProtocols 共用这一位。
const secureProtocolsTLS12 = 0x0800

// localSignals 是各平台只读取证得到的原始值；解释逻辑统一放在 interpretLocalTLS，
// 这样在非 Windows 上也能用假数据做单元测试。
type localSignals struct {
	OSName    string
	OSVersion string
	Arch      string

	// Platform 取 runtime.GOOS（windows / darwin / linux）。各平台的 TLS 1.2 能力来源不同：
	// Windows 靠注册表开关，macOS 没有开关、由系统网络栈默认提供。
	Platform string

	// HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings\SecureProtocols
	SecureProtocols   uint32
	SecureProtocolsOK bool

	// HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Internet Settings\WinHttp\DefaultSecureProtocols
	WinHTTPDefault   uint32
	WinHTTPDefaultOK bool

	// HKLM\SYSTEM\CurrentControlSet\Control\SecurityProviders\SCHANNEL\Protocols\TLS 1.2\Client
	// 取值：enabled / disabled / disabledByDefault / absent
	SchannelTLS12 string

	RegistryErr string
}

// LocalTLS 是本机对 TLS 1.2 的支持情况。全程只读，绝不修改注册表。
type LocalTLS struct {
	OSName    string
	OSVersion string
	Arch      string
	Platform  string

	SecureProtocols   uint32
	SecureProtocolsOK bool
	WinHTTPDefault    uint32
	WinHTTPDefaultOK  bool
	SchannelTLS12     string

	ProbeState  string // off / ok / fail / skipped
	ProbeDetail string

	Conclusion string // 已启用 / 未启用 / 无法判定
	Reasons    []Reason
	Notes      []string
}

func interpretLocalTLS(s localSignals) *LocalTLS {
	l := &LocalTLS{
		OSName:            s.OSName,
		OSVersion:         s.OSVersion,
		Arch:              s.Arch,
		Platform:          s.Platform,
		SecureProtocols:   s.SecureProtocols,
		SecureProtocolsOK: s.SecureProtocolsOK,
		WinHTTPDefault:    s.WinHTTPDefault,
		WinHTTPDefaultOK:  s.WinHTTPDefaultOK,
		SchannelTLS12:     s.SchannelTLS12,
		ProbeState:        "off",
	}
	if s.RegistryErr != "" {
		l.Notes = append(l.Notes, "读取注册表失败："+s.RegistryErr)
	}
	if s.Platform == "darwin" {
		// macOS 没有 IE / Schannel 那种 TLS 开关，三档结论无从谈起；
		// 如实标「不适用」，并把能力判断交给各目标的 TLS 层与可选系统栈实测。
		l.Notes = append(l.Notes,
			"macOS 没有 IE/Schannel 那样的 TLS 注册表开关：TLS 1.2/1.3 由系统网络栈提供，现行 macOS 默认启用",
			"浏览器能否打开目标，以各目标的 TLS 层结果为准；要实测系统栈可加 --system-tls-probe")
		l.Conclusion = "不适用"
		return l
	}

	ieOn := s.SecureProtocolsOK && s.SecureProtocols&secureProtocolsTLS12 != 0
	winhttpOn := s.WinHTTPDefaultOK && s.WinHTTPDefault&secureProtocolsTLS12 != 0
	schannelOff := s.SchannelTLS12 == "disabled" || s.SchannelTLS12 == "disabledByDefault"
	schannelOn := s.SchannelTLS12 == "enabled"

	if !s.SecureProtocolsOK && s.RegistryErr == "" {
		l.Notes = append(l.Notes, "未读到 IE 高级选项（SecureProtocols 缺失，按 Win7 默认视为未勾选 TLS 1.2）")
	}
	if s.SecureProtocolsOK {
		l.Notes = append(l.Notes, fmt.Sprintf(
			"IE 高级选项 SecureProtocols=0x%x（%s TLS 1.2）",
			s.SecureProtocols, onOff(ieOn)))
	}
	if s.WinHTTPDefaultOK {
		l.Notes = append(l.Notes, fmt.Sprintf(
			"WinHTTP DefaultSecureProtocols=0x%x（%s TLS 1.2）",
			s.WinHTTPDefault, onOff(winhttpOn)))
	}
	switch s.SchannelTLS12 {
	case "enabled":
		l.Notes = append(l.Notes, "Schannel TLS 1.2 客户端：显式启用（Enabled=1）")
	case "disabled":
		l.Notes = append(l.Notes, "Schannel TLS 1.2 客户端：显式禁用（Enabled=0）")
	case "disabledByDefault":
		l.Notes = append(l.Notes, "Schannel TLS 1.2 客户端：默认禁用（DisabledByDefault=1 且未启用）")
	}

	switch {
	case s.RegistryErr != "" && !s.SecureProtocolsOK && s.SchannelTLS12 == "":
		l.Conclusion = "无法判定"
	case schannelOff:
		l.Conclusion = "未启用"
	case schannelOn || winhttpOn || ieOn:
		l.Conclusion = "已启用"
	default:
		// Win7 默认不勾 TLS 1.2，因此「没有任何启用证据」按未启用处理。
		l.Conclusion = "未启用"
	}

	if l.Conclusion == "未启用" {
		l.Reasons = append(l.Reasons, Reason{
			Code:  ReasonLocalTLS12Off,
			Level: VerdictWarn,
			Text:  reasonText[ReasonLocalTLS12Off],
		})
	}
	return l
}

func onOff(v bool) string {
	if v {
		return "已启用"
	}
	return "未启用"
}

// applyProbe 合并系统栈实测结论。实测能协商时以实测为准，
// 因为注册表推断不覆盖组策略与第三方安全软件注入的情况。
func (l *LocalTLS) applyProbe(state, detail string) {
	l.ProbeState = state
	l.ProbeDetail = detail
	switch state {
	case "ok":
		if l.Conclusion != "已启用" {
			l.Conclusion = "已启用"
			l.Reasons = nil
			l.Notes = append(l.Notes, "系统栈实测可协商 TLS 1.2，结论以实测为准")
		}
	case "fail":
		l.Conclusion = "未启用"
		found := false
		for _, rs := range l.Reasons {
			if rs.Code == ReasonSystemTLSFail {
				found = true
			}
		}
		if !found {
			l.Reasons = append(l.Reasons, Reason{
				Code:  ReasonSystemTLSFail,
				Level: VerdictWarn,
				Text:  reasonText[ReasonSystemTLSFail],
			})
		}
	}
}

// tlsSummary 是一行结论，报告与复制文本共用。
func (l *LocalTLS) tlsSummary() string {
	if l == nil {
		return "未检测"
	}
	s := l.Conclusion
	if l.Conclusion == "不适用" {
		s = "不适用（macOS 系统栈默认启用 TLS 1.2，无注册表开关）"
	}
	if l.ProbeState == "ok" {
		s += "（系统栈实测通过）"
	}
	if l.ProbeState == "fail" {
		s += "（系统栈实测失败）"
	}
	if l.ProbeState == "skipped" {
		s += "（系统栈实测跳过）"
	}
	return s
}

func (l *LocalTLS) osText() string {
	if l == nil {
		return "-"
	}
	parts := []string{}
	if l.OSName != "" {
		parts = append(parts, l.OSName)
	}
	if l.OSVersion != "" {
		parts = append(parts, l.OSVersion)
	}
	if l.Arch != "" {
		parts = append(parts, l.Arch)
	}
	if len(parts) == 0 {
		return "-"
	}
	return strings.Join(parts, " / ")
}

// gatherLocalTLS 由平台层实现：Windows 读注册表，macOS 采集系统版本（不适用注册表口径），
// Linux 明确返回无法判定。
func gatherLocalTLS() *LocalTLS {
	return interpretLocalTLS(platformLocalSignals())
}
