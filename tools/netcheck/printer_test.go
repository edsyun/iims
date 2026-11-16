package main

import (
	"strings"
	"testing"
	"time"
)

func TestDisplayWidth(t *testing.T) {
	cases := map[string]int{
		"abc":   3,
		"应用":    4,
		"https": 5,
		"":      0,
	}
	for s, want := range cases {
		if got := displayWidth(s); got != want {
			t.Errorf("%q 宽度应为 %d，实际 %d", s, want, got)
		}
	}
}

func TestPadRight(t *testing.T) {
	if got := padRight("应用", 6); got != "应用  " {
		t.Fatalf("CJK 补空格不对：%q", got)
	}
	if got := padRight("abcdef", 3); got != "abcdef" {
		t.Fatalf("超长不应截断：%q", got)
	}
}

func TestTruncateDisplay(t *testing.T) {
	got := truncateDisplay("pos-update-txyprod-cos.cdf-hn.com", 12)
	if displayWidth(got) > 12 {
		t.Fatalf("截断后超宽：%q（%d）", got, displayWidth(got))
	}
	if !strings.HasSuffix(got, "…") {
		t.Fatalf("截断应带省略号：%q", got)
	}
	if got := truncateDisplay("短", 12); got != "短" {
		t.Fatalf("不超宽不应改动：%q", got)
	}
}

func TestShortEndpoint(t *testing.T) {
	tg := Target{Scheme: "https", Host: "posstore.cdf-hn.com", Port: 443}
	if got := shortEndpoint(tg); got != "https posstore.cdf-hn.com:443" {
		t.Fatalf("地址列不对：%q", got)
	}
}

func TestRenderConsoleSections(t *testing.T) {
	meta, results, local, sugs := sampleReport()
	out := stripColorMarks(renderConsole(meta, "内置清单", 12, 12, testOptions(), results, local, sugs, false))
	for _, want := range []string{
		"IIMS 联通性检测",
		"目标清单 内置清单（12 条，启用 12 条）",
		"汇总：PASS 1",
		"WARN 1",
		"本机 TLS 1.2：未启用",
		"处置建议",
		"HTTP_403",
	} {
		if !strings.Contains(out, want) {
			t.Errorf("控制台输出缺少 %q\n%s", want, out)
		}
	}
	// 通过项默认不展开细节，避免 12 条目标刷屏。
	if strings.Contains(out, "[file-47]") {
		t.Error("默认不应展开通过项的明细")
	}
}

func TestRenderConsoleVerbose(t *testing.T) {
	meta, results, local, sugs := sampleReport()
	out := stripColorMarks(renderConsole(meta, "内置清单", 12, 12, testOptions(), results, local, sugs, true))
	if !strings.Contains(out, "TLS1.2") || !strings.Contains(out, "[file-47]") {
		t.Fatalf("verbose 应展开每层明细：\n%s", out)
	}
}

func TestRenderLocalTLS(t *testing.T) {
	l := &LocalTLS{
		OSName: "Windows 7", Conclusion: "未启用",
		Reasons: []Reason{{Code: ReasonLocalTLS12Off}},
		Notes:   []string{"IE 高级选项未勾选 TLS 1.2"},
	}
	out := stripColorMarks(renderLocalTLS(l))
	if !strings.Contains(out, "结论：未启用") || !strings.Contains(out, "处置：") {
		t.Fatalf("本机检测输出不完整：\n%s", out)
	}
	on := stripColorMarks(renderLocalTLS(&LocalTLS{Conclusion: "已启用"}))
	if !strings.Contains(on, "无需调整") {
		t.Fatalf("已启用时应给出正面结论：\n%s", on)
	}
}

func TestRenderConsoleTableFits80Columns(t *testing.T) {
	var results []Result
	enabled := 0
	for _, tg := range builtinTargets() {
		results = append(results, Result{Target: tg, Verdict: VerdictPass, Elapsed: 123 * time.Millisecond})
		if tg.Enabled {
			enabled++
		}
	}
	out := stripColorMarks(renderConsole(ReportMeta{Version: "1.0.0"}, "内置清单", len(results), enabled, testOptions(), results, nil, nil, false))
	inTable := false
	for _, line := range strings.Split(out, "\n") {
		if strings.HasPrefix(line, "#  ") {
			inTable = true
		}
		if inTable && strings.HasPrefix(line, "---") {
			inTable = false
			continue
		}
		if inTable && displayWidth(line) > 80 {
			t.Errorf("表格行超过 Win7 默认 80 列：%d 宽 %q", displayWidth(line), line)
		}
	}
}

func TestRenderProgress(t *testing.T) {
	r := Result{Target: Target{Name: "posstore"}, Verdict: VerdictFail}
	line := stripColorMarks(renderProgress(3, 12, r))
	if !strings.HasPrefix(line, "[3/12] posstore") || !strings.Contains(line, "FAIL") {
		t.Fatalf("进度行不对：%q", line)
	}
}
