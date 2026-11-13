package main

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func sampleReport() (ReportMeta, []Result, *LocalTLS, []Suggestion) {
	meta := ReportMeta{
		Version:   "0.1.0",
		StartedAt: time.Date(2026, 11, 13, 10, 0, 0, 0, time.UTC),
		Machine:   "PC<01>",
		OS:        "Windows 7 Professional / 6.1.7601 / AMD64",
		EgressIP:  "10.1.2.3",
		Elapsed:   3 * time.Second,
	}
	results := []Result{
		{
			Target: Target{Name: "posstore", Group: "应用", Host: "posstore.cdf-hn.com", Port: 443,
				Scheme: "https", Path: "/pos/adm/", Expect: "2xx", Enabled: true},
			DNS:  Layer{Attempted: true, OK: true, Elapsed: 2 * time.Millisecond, Detail: "10.1.1.1（2ms）"},
			TCP:  Layer{Attempted: true, OK: true, Elapsed: 12 * time.Millisecond, Detail: "连接 12ms"},
			TLS:  Layer{Attempted: true, OK: true, Elapsed: 40 * time.Millisecond, Detail: "TLS1.2"},
			HTTP: Layer{Attempted: true, Elapsed: 60 * time.Millisecond, Detail: "403 Forbidden", Reason: ReasonHTTP403, Level: VerdictWarn},
			Cert: &CertInfo{CN: "posstore.cdf-hn.com", Issuer: "corp-ca", DaysLeft: 30,
				NotAfter: time.Date(2026, 12, 13, 0, 0, 0, 0, time.UTC)},
			Reasons: []Reason{{Code: ReasonHTTP403, Level: VerdictWarn, Text: "HTTP 403 访问被拒绝"}},
			Verdict: VerdictWarn,
			Elapsed: 120 * time.Millisecond,
		},
		{
			Target:  Target{Name: "file-47", Group: "文件", Host: "10.181.8.47", Port: 80, Scheme: "http", Path: "/", Expect: "any", Enabled: true},
			DNS:     Layer{Attempted: true, OK: true, Detail: "10.181.8.47（IP 直连）"},
			TCP:     Layer{Attempted: true, OK: true, Detail: "连接 5ms"},
			HTTP:    Layer{Attempted: true, OK: true, Detail: "200 OK"},
			Verdict: VerdictPass,
			Elapsed: 20 * time.Millisecond,
		},
	}
	local := &LocalTLS{
		OSName: "Windows 7 Professional", OSVersion: "6.1.7601", Arch: "AMD64",
		Conclusion: "未启用",
		Reasons:    []Reason{{Code: ReasonLocalTLS12Off, Level: VerdictWarn, Text: reasonText[ReasonLocalTLS12Off]}},
		Notes:      []string{"IE 高级选项 SecureProtocols=0x0a0（未启用 TLS 1.2）"},
	}
	sugs := []Suggestion{{Code: ReasonHTTP403, Text: reasonSuggestion[ReasonHTTP403]}}
	return meta, results, local, sugs
}

func TestBuildCopyText(t *testing.T) {
	meta, results, local, sugs := sampleReport()
	text := buildCopyText(meta, "内置清单", 12, 12, results, local, sugs)

	for _, want := range []string{
		"IIMS 联通性检测结果",
		"汇总：PASS 1 / WARN 1 / FAIL 0",
		"[WARN] posstore",
		"https://posstore.cdf-hn.com/pos/adm/",
		"原因：HTTP 403 访问被拒绝",
		"证书：",
		"本机 TLS 1.2：未启用",
		"[HTTP_403]",
	} {
		if !strings.Contains(text, want) {
			t.Errorf("复制文本缺少 %q\n%s", want, text)
		}
	}
	if strings.Contains(text, "\r\n") {
		t.Error("复制文本内部应统一 \\n，写剪贴板时再转 CRLF")
	}
}

func TestBuildCSV(t *testing.T) {
	_, results, _, _ := sampleReport()
	data, err := buildCSV(results)
	if err != nil {
		t.Fatalf("生成 CSV 失败：%v", err)
	}
	if !bytes.HasPrefix(data, []byte("\xef\xbb\xbf")) {
		t.Fatal("CSV 应带 UTF-8 BOM（Excel 中文不乱码）")
	}
	s := string(data)
	if !strings.Contains(s, "\r\n") {
		t.Fatal("CSV 应使用 CRLF 换行")
	}
	for _, want := range []string{"名称,分组,协议,地址", "posstore", "链受信", "HTTP_403"} {
		if !strings.Contains(s, want) {
			t.Errorf("CSV 缺少 %q", want)
		}
	}
	if strings.Count(s, "\r\n") != 3 { // 表头 + 2 行
		t.Errorf("CSV 行数不对：%d", strings.Count(s, "\r\n"))
	}
}

func TestBuildJSON(t *testing.T) {
	meta, results, local, sugs := sampleReport()
	data, err := buildJSON(meta, "内置清单", 12, 12, results, local, sugs)
	if err != nil {
		t.Fatalf("生成 JSON 失败：%v", err)
	}
	var got struct {
		Tool    string `json:"tool"`
		Summary Summary
		Targets []struct {
			Name    string `json:"name"`
			Verdict string `json:"verdict"`
		} `json:"targets"`
		LocalTLS struct {
			Conclusion string `json:"conclusion"`
		} `json:"local_tls"`
	}
	if err := json.Unmarshal(data, &got); err != nil {
		t.Fatalf("JSON 不合法：%v", err)
	}
	if got.Tool != "iims-netcheck" || len(got.Targets) != 2 || got.Summary.Warn != 1 {
		t.Fatalf("JSON 内容不对：%+v", got)
	}
	if got.LocalTLS.Conclusion != "未启用" {
		t.Fatalf("本机 TLS 结论未写入 JSON：%+v", got.LocalTLS)
	}
}

func TestBuildHTML(t *testing.T) {
	meta, results, local, sugs := sampleReport()
	copyText := buildCopyText(meta, "内置清单", 12, 12, results, local, sugs)
	data, err := buildHTML(meta, "内置清单", 12, 12, testOptions(), results, local, sugs, copyText)
	if err != nil {
		t.Fatalf("生成 HTML 失败：%v", err)
	}
	s := string(data)
	for _, want := range []string{
		"<!DOCTYPE html>",
		`http-equiv="X-UA-Compatible" content="IE=edge"`,
		"IIMS 联通性检测报告",
		"document.execCommand('copy')",
		"复制全部结果",
		"PC&lt;01&gt;", // 机器名已转义
		"HTTP_403",
		"本机 TLS 1.2",
	} {
		if !strings.Contains(s, want) {
			t.Errorf("HTML 缺少 %q", want)
		}
	}
	for _, banned := range []string{"<details", "<script src=", "https://cdn"} {
		if strings.Contains(s, banned) {
			t.Errorf("HTML 不应包含 %q（IE11 兼容与离线自包含）", banned)
		}
	}
}

func TestStripColorMarks(t *testing.T) {
	s := colorVerdict("PASS") + " 文本 " + colorVerdict("FAIL")
	got := stripColorMarks(s)
	if got != "PASS 文本 FAIL" {
		t.Fatalf("去标记结果不对：%q", got)
	}
}

func TestToCRLF(t *testing.T) {
	got := toCRLF("a\nb\r\nc")
	if got != "a\r\nb\r\nc" {
		t.Fatalf("CRLF 转换不对：%q", got)
	}
}
