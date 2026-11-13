package main

import (
	"runtime"
	"testing"
)

func TestTLS12BitValue(t *testing.T) {
	// 微软文档：TLS 1.0=0x80、TLS 1.1=0x200、TLS 1.2=0x800，0xA80 即三者全开。
	if secureProtocolsTLS12 != 0x0800 {
		t.Fatalf("TLS 1.2 位应为 0x800，实际 0x%x", secureProtocolsTLS12)
	}
}

func TestInterpretLocalTLSOff(t *testing.T) {
	l := interpretLocalTLS(localSignals{
		OSName:            "Windows 7 Professional",
		SecureProtocols:   0x0a0, // SSL3 + TLS1.0，未勾 TLS1.2（0x800）
		SecureProtocolsOK: true,
		SchannelTLS12:     "absent",
	})
	if l.Conclusion != "未启用" {
		t.Fatalf("IE 未勾 TLS 1.2 应判未启用，实际 %s", l.Conclusion)
	}
	if len(l.Reasons) != 1 || l.Reasons[0].Code != ReasonLocalTLS12Off {
		t.Fatalf("应给出 LOCAL_TLS12_OFF，实际 %+v", l.Reasons)
	}
	if len(l.Notes) == 0 {
		t.Fatal("应记录取证明细")
	}
}

func TestInterpretLocalTLSOn(t *testing.T) {
	l := interpretLocalTLS(localSignals{
		SecureProtocols:   0xa80,
		SecureProtocolsOK: true,
	})
	if l.Conclusion != "已启用" {
		t.Fatalf("0xa80 含 TLS 1.2 位，应判已启用，实际 %s", l.Conclusion)
	}
	if len(l.Reasons) != 0 {
		t.Fatalf("已启用不应带警告：%+v", l.Reasons)
	}
}

func TestInterpretLocalTLSSchannelDisabledOverridesIE(t *testing.T) {
	l := interpretLocalTLS(localSignals{
		SecureProtocols:   0xa80,
		SecureProtocolsOK: true,
		SchannelTLS12:     "disabled",
	})
	if l.Conclusion != "未启用" {
		t.Fatalf("Schannel 显式禁用时以系统栈为准，实际 %s", l.Conclusion)
	}
}

func TestInterpretLocalTLSWinHTTPOn(t *testing.T) {
	l := interpretLocalTLS(localSignals{
		WinHTTPDefault:   0xa80,
		WinHTTPDefaultOK: true,
	})
	if l.Conclusion != "已启用" {
		t.Fatalf("WinHTTP 打开 TLS 1.2 应判已启用，实际 %s", l.Conclusion)
	}
}

func TestInterpretLocalTLSUnknown(t *testing.T) {
	l := interpretLocalTLS(localSignals{
		RegistryErr:   "拒绝访问",
		SchannelTLS12: "",
	})
	if l.Conclusion != "无法判定" {
		t.Fatalf("注册表读不到时应为无法判定，实际 %s", l.Conclusion)
	}
	if len(l.Reasons) != 0 {
		t.Fatalf("无法判定不应编造警告：%+v", l.Reasons)
	}
}

func TestApplyProbe(t *testing.T) {
	l := interpretLocalTLS(localSignals{SecureProtocols: 0x0a0, SecureProtocolsOK: true})
	l.applyProbe("ok", "Schannel 成功协商 TLS 1.2")
	if l.Conclusion != "已启用" {
		t.Fatalf("实测通过应以实测为准，实际 %s", l.Conclusion)
	}
	if len(l.Reasons) != 0 {
		t.Fatalf("实测通过后应清掉未启用警告：%+v", l.Reasons)
	}

	l2 := interpretLocalTLS(localSignals{SecureProtocols: 0xa80, SecureProtocolsOK: true})
	l2.applyProbe("fail", "握手失败")
	if l2.Conclusion != "未启用" {
		t.Fatalf("实测失败应判未启用，实际 %s", l2.Conclusion)
	}
	found := false
	for _, rs := range l2.Reasons {
		if rs.Code == ReasonSystemTLSFail {
			found = true
		}
	}
	if !found {
		t.Fatalf("应带 SYSTEM_TLS12_FAIL：%+v", l2.Reasons)
	}

	l3 := interpretLocalTLS(localSignals{SecureProtocols: 0xa80, SecureProtocolsOK: true})
	l3.applyProbe("skipped", "本机无 curl")
	if l3.Conclusion != "已启用" {
		t.Fatalf("跳过实测不应改变注册表结论，实际 %s", l3.Conclusion)
	}
}

func TestLocalTLSSummaryAndOSText(t *testing.T) {
	l := &LocalTLS{OSName: "Windows 7", OSVersion: "6.1.7601", Arch: "AMD64", Conclusion: "未启用"}
	if got := l.osText(); got != "Windows 7 / 6.1.7601 / AMD64" {
		t.Fatalf("系统描述不对：%s", got)
	}
	if got := l.tlsSummary(); got != "未启用" {
		t.Fatalf("摘要不对：%s", got)
	}
	var nilLocal *LocalTLS
	if got := nilLocal.tlsSummary(); got != "未检测" {
		t.Fatalf("nil 摘要不对：%s", got)
	}
}

func TestInterpretLocalTLSNotApplicableOnDarwin(t *testing.T) {
	l := interpretLocalTLS(localSignals{
		OSName:    "macOS",
		OSVersion: "14.5",
		Arch:      "arm64",
		Platform:  "darwin",
	})
	if l.Conclusion != "不适用" {
		t.Fatalf("macOS 应判不适用，实际 %s", l.Conclusion)
	}
	if len(l.Reasons) != 0 {
		t.Fatalf("macOS 不适用不应带原因：%+v", l.Reasons)
	}
	if len(l.Notes) < 2 {
		t.Fatalf("应说明 macOS 的 TLS 口径，实际 %+v", l.Notes)
	}
	want := "不适用（macOS 系统栈默认启用 TLS 1.2，无注册表开关）"
	if got := l.tlsSummary(); got != want {
		t.Fatalf("摘要不对：%s", got)
	}
}

func TestDarwinProbeOutcomeOverridesConclusion(t *testing.T) {
	base := localSignals{OSName: "macOS", Platform: "darwin"}

	l := interpretLocalTLS(base)
	l.applyProbe("ok", "SecureTransport 成功协商 TLS 1.2")
	if l.Conclusion != "已启用" {
		t.Fatalf("实测通过应判已启用，实际 %s", l.Conclusion)
	}

	l2 := interpretLocalTLS(base)
	l2.applyProbe("fail", "SecureTransport 无法协商 TLS 1.2")
	if l2.Conclusion != "未启用" {
		t.Fatalf("实测失败应判未启用，实际 %s", l2.Conclusion)
	}
	found := false
	for _, rs := range l2.Reasons {
		if rs.Code == ReasonSystemTLSFail {
			found = true
		}
	}
	if !found {
		t.Fatalf("实测失败应带 SYSTEM_TLS12_FAIL：%+v", l2.Reasons)
	}
}

func TestSystemTLSBackendMatchesPlatform(t *testing.T) {
	name, token := systemTLSBackend()
	switch runtime.GOOS {
	case "windows":
		if name != "Schannel" || token != "Schannel" {
			t.Fatalf("Windows 应为 Schannel，实际 %q/%q", name, token)
		}
	case "darwin":
		if name != "SecureTransport" || token != "SecureTransport" {
			t.Fatalf("macOS 应为 SecureTransport，实际 %q/%q", name, token)
		}
	default:
		if token != "" {
			t.Fatalf("其它平台不应做系统栈实测，实际 %q", token)
		}
	}
}
