package main

import (
	"errors"
	"testing"
)

func TestEvaluateHTTPStatus(t *testing.T) {
	cases := []struct {
		name   string
		expect string
		status int
		ok     bool
		level  string
		reason string
	}{
		{"链路通任意 403", "any", 403, true, "", ""},
		{"链路通任意 500", "any", 500, true, "", ""},
		{"2xx 200", "2xx", 200, true, "", ""},
		{"2xx 跳转记警告", "2xx", 301, false, VerdictWarn, ReasonHTTP3xx},
		{"strict 跳转失败", "strict", 302, false, VerdictFail, ReasonHTTP3xx},
		{"3xx 口径 302", "3xx", 302, true, "", ""},
		{"3xx 口径遇到 200", "3xx", 200, false, VerdictFail, ReasonHTTPStatus},
		{"2xx 遇到 401 记警告", "2xx", 401, false, VerdictWarn, ReasonHTTP401},
		{"2xx 遇到 403 记警告", "2xx", 403, false, VerdictWarn, ReasonHTTP403},
		{"strict 遇到 403 失败", "strict", 403, false, VerdictFail, ReasonHTTP403},
		{"2xx 遇到 500 失败", "2xx", 500, false, VerdictFail, ReasonHTTP5xx},
		{"具体码匹配", "204", 204, true, "", ""},
		{"具体码不匹配", "204", 200, false, VerdictFail, ReasonHTTPStatus},
		{"具体码遇到 403", "200", 403, false, VerdictFail, ReasonHTTP403},
		{"具体码遇到 503", "200", 503, false, VerdictFail, ReasonHTTP5xx},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			ok, level, reason := evaluateHTTPStatus(Target{Expect: c.expect}, c.status)
			if ok != c.ok || level != c.level || reason != c.reason {
				t.Fatalf("want (%v,%q,%q)，实际 (%v,%q,%q)", c.ok, c.level, c.reason, ok, level, reason)
			}
		})
	}
}

func TestEvaluateHTTPStatusEveryNonExpected4xxFails(t *testing.T) {
	ok, level, reason := evaluateHTTPStatus(Target{Expect: "2xx"}, 404)
	if ok || level != VerdictFail || reason != ReasonHTTPStatus {
		t.Fatalf("404 在 2xx 口径下应判失败，实际 (%v,%q,%q)", ok, level, reason)
	}
}

func TestEvaluateHTTPError(t *testing.T) {
	redirect := errors.New("重定向超过 5 次")

	reason, level, _ := evaluateHTTPError(Target{Expect: "2xx"}, redirect)
	if reason != ReasonHTTP3xx || level != VerdictWarn {
		t.Fatalf("默认口径下重定向超限记警告，实际 %s/%s", reason, level)
	}
	reason, level, _ = evaluateHTTPError(Target{Expect: "strict"}, redirect)
	if reason != ReasonHTTP3xx || level != VerdictFail {
		t.Fatalf("strict 口径下重定向超限记失败，实际 %s/%s", reason, level)
	}

	reason, level, _ = evaluateHTTPError(Target{Expect: "any"}, errors.New("EOF"))
	if reason != ReasonHTTPNoResponse || level != VerdictWarn {
		t.Fatalf("链路通口径下无响应记警告，实际 %s/%s", reason, level)
	}
	reason, level, _ = evaluateHTTPError(Target{Expect: "2xx"}, errors.New("EOF"))
	if reason != ReasonHTTPError || level != VerdictFail {
		t.Fatalf("2xx 口径下请求失败记失败，实际 %s/%s", reason, level)
	}
}
