package main

import (
	"strings"
	"testing"
	"time"
)

func TestFinalizePrecedence(t *testing.T) {
	cases := []struct {
		name    string
		reasons []Reason
		want    string
	}{
		{"无问题", nil, VerdictPass},
		{"只有警告", []Reason{{Code: ReasonCertExpiring, Level: VerdictWarn}}, VerdictWarn},
		{"警告加失败", []Reason{
			{Code: ReasonCertExpiring, Level: VerdictWarn},
			{Code: ReasonTCPTimeout, Level: VerdictFail},
		}, VerdictFail},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			r := Result{Reasons: c.reasons}
			r.finalize()
			if r.Verdict != c.want {
				t.Fatalf("want %s, got %s", c.want, r.Verdict)
			}
		})
	}
}

func TestSortResultsFailFirst(t *testing.T) {
	results := []Result{
		{Target: Target{Name: "a"}, Verdict: VerdictPass},
		{Target: Target{Name: "b"}, Verdict: VerdictFail},
		{Target: Target{Name: "c"}, Verdict: VerdictWarn},
		{Target: Target{Name: "d"}, Verdict: VerdictFail},
	}
	sortResults(results)
	got := []string{results[0].Target.Name, results[1].Target.Name, results[2].Target.Name, results[3].Target.Name}
	want := []string{"b", "d", "c", "a"}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("排序应为 %v，实际 %v", want, got)
		}
	}
}

func TestKeyEvidenceTruncatesAndFlattens(t *testing.T) {
	r := Result{
		DNS:  Layer{Attempted: true, Detail: strings.Repeat("长", 300)},
		TCP:  Layer{Attempted: true, Detail: "连接 12ms"},
		HTTP: Layer{Attempted: true, Detail: "200 OK\n第二行"},
	}
	s := r.keyEvidence()
	if strings.ContainsAny(s, "\r\n|") {
		t.Fatalf("证据不应含换行或竖线：%q", s)
	}
	if len([]rune(s)) > 241 {
		t.Fatalf("证据应截断到 240 字以内，实际 %d", len([]rune(s)))
	}
}

func TestKeyEvidenceEmpty(t *testing.T) {
	r := Result{}
	if got := r.keyEvidence(); got != "-" {
		t.Fatalf("空证据应返回 -，实际 %q", got)
	}
}

func TestReasonCodesDedup(t *testing.T) {
	r := Result{Reasons: []Reason{
		{Code: ReasonHTTP403}, {Code: ReasonHTTP403}, {Code: ReasonCertExpiring},
	}}
	if got := r.reasonCodes(); got != "HTTP_403,CERT_EXPIRING" {
		t.Fatalf("原因码应去重，实际 %q", got)
	}
	empty := Result{}
	if got := empty.reasonCodes(); got != "-" {
		t.Fatalf("无原因应返回 -，实际 %q", got)
	}
}

func TestSummarize(t *testing.T) {
	s := summarize([]Result{
		{Verdict: VerdictPass}, {Verdict: VerdictWarn}, {Verdict: VerdictFail}, {Verdict: VerdictPass},
	})
	if s.Pass != 2 || s.Warn != 1 || s.Fail != 1 {
		t.Fatalf("汇总不对：%+v", s)
	}
}

func TestCollectSuggestionsDedup(t *testing.T) {
	local := &LocalTLS{Conclusion: "未启用", Reasons: []Reason{{Code: ReasonLocalTLS12Off}}}
	results := []Result{
		{Reasons: []Reason{{Code: ReasonHTTP403}, {Code: ReasonHTTP403}}},
		{Reasons: []Reason{{Code: ReasonCertExpiring}}},
	}
	sugs := collectSuggestions(results, local)
	seen := map[string]int{}
	for _, s := range sugs {
		seen[s.Code]++
	}
	if seen[ReasonHTTP403] != 1 || seen[ReasonCertExpiring] != 1 || seen[ReasonLocalTLS12Off] != 1 {
		t.Fatalf("建议应去重：%+v", sugs)
	}
}

func TestDurationText(t *testing.T) {
	cases := []struct {
		d    time.Duration
		want string
	}{
		{0, "<1ms"},
		{1200 * time.Microsecond, "1ms"},
		{1500 * time.Millisecond, "1.50s"},
	}
	for _, c := range cases {
		if got := durationText(c.d); got != c.want {
			t.Errorf("%v 应为 %s，实际 %s", c.d, c.want, got)
		}
	}
}

func TestAllReasonCodesHaveTextAndSuggestion(t *testing.T) {
	codes := []string{
		ReasonDNSFail, ReasonTCPTimeout, ReasonTCPRefused, ReasonTCPError,
		ReasonTLSHandshake, ReasonTLS12Unsupported,
		ReasonCertChain, ReasonCertName, ReasonCertExpired, ReasonCertExpiring,
		ReasonHTTP3xx, ReasonHTTP401, ReasonHTTP403, ReasonHTTP5xx, ReasonHTTPStatus,
		ReasonHTTPNoResponse, ReasonHTTPError, ReasonLocalTLS12Off, ReasonSystemTLSFail,
	}
	for _, c := range codes {
		if reasonText[c] == "" {
			t.Errorf("原因码 %s 缺少中文说明", c)
		}
		if reasonSuggestion[c] == "" {
			t.Errorf("原因码 %s 缺少处置建议", c)
		}
	}
}
