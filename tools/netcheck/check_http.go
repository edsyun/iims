package main

import (
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"
)

type httpProbeOutcome struct {
	Layer    Layer
	Hops     []Hop
	FinalURL string
}

func checkHTTP(t Target, timeout time.Duration, retry int) httpProbeOutcome {
	start := time.Now()
	var hops []Hop
	var finalURL string
	var status int
	var lastErr error
	for attempt := 0; attempt <= retry; attempt++ {
		hops, finalURL, status, lastErr = doHTTP(t, timeout)
		if lastErr == nil {
			break
		}
		if attempt < retry {
			time.Sleep(200 * time.Millisecond)
		}
	}

	l := Layer{Attempted: true, Elapsed: time.Since(start)}
	if lastErr != nil {
		l.Reason, l.Level, l.Detail = evaluateHTTPError(t, lastErr)
		return httpProbeOutcome{Layer: l, Hops: hops, FinalURL: finalURL}
	}

	ok, level, reason := evaluateHTTPStatus(t, status)
	l.OK = ok
	l.Level = level
	l.Reason = reason
	if text := http.StatusText(status); text != "" {
		l.Detail = fmt.Sprintf("%d %s（%s） %s", status, text, durationText(l.Elapsed), finalURL)
	} else {
		l.Detail = fmt.Sprintf("%d（%s） %s", status, durationText(l.Elapsed), finalURL)
	}
	return httpProbeOutcome{Layer: l, Hops: hops, FinalURL: finalURL}
}

// doHTTP 手动跟随最多 5 次重定向，保留每一跳的状态码，便于现场判断 SSO/网关跳转。
func doHTTP(t Target, timeout time.Duration) ([]Hop, string, int, error) {
	client := &http.Client{
		Timeout: timeout,
		Transport: &http.Transport{
			// 证书结论由 TLS 层负责；这里只判断页面是否有响应。
			TLSClientConfig:   &tls.Config{InsecureSkipVerify: true},
			DisableKeepAlives: true,
		},
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}

	current := targetURL(t)
	var hops []Hop
	for i := 0; i < 6; i++ {
		req, err := http.NewRequest("GET", current, nil)
		if err != nil {
			return hops, current, 0, err
		}
		if t.HostHeader != "" {
			req.Host = t.HostHeader
		}
		req.Header.Set("User-Agent", "IIMS-netcheck/"+version)
		resp, err := client.Do(req)
		if err != nil {
			return hops, current, 0, err
		}
		hops = append(hops, Hop{URL: current, Status: resp.StatusCode})
		loc := resp.Header.Get("Location")
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 32*1024))
		resp.Body.Close()

		if resp.StatusCode >= 300 && resp.StatusCode < 400 && loc != "" {
			next, parseErr := resp.Request.URL.Parse(loc)
			if parseErr != nil {
				return hops, current, resp.StatusCode, nil
			}
			current = next.String()
			continue
		}
		return hops, current, resp.StatusCode, nil
	}
	return hops, current, 0, errors.New("重定向超过 5 次")
}

// evaluateHTTPStatus 落实「401/403 可配置」：默认 2xx 口径下记 WARN，
// strict 或具体状态码口径下记 FAIL，any 口径下视为链路通。
func evaluateHTTPStatus(t Target, status int) (ok bool, level, reason string) {
	exp := strings.ToLower(t.Expect)
	if exp == "any" {
		return true, "", ""
	}

	// 具体状态码口径：只认精确匹配，其余一律失败。
	if isNumericExpect(exp) {
		if exp == strconv.Itoa(status) {
			return true, "", ""
		}
		switch {
		case status >= 300 && status < 400:
			return false, VerdictFail, ReasonHTTP3xx
		case status == 401:
			return false, VerdictFail, ReasonHTTP401
		case status == 403:
			return false, VerdictFail, ReasonHTTP403
		case status >= 500:
			return false, VerdictFail, ReasonHTTP5xx
		default:
			return false, VerdictFail, ReasonHTTPStatus
		}
	}

	switch {
	case status >= 200 && status < 300:
		if exp == "3xx" {
			return false, VerdictFail, ReasonHTTPStatus
		}
		return true, "", ""

	case status >= 300 && status < 400:
		if exp == "3xx" {
			return true, "", ""
		}
		if exp == "strict" {
			return false, VerdictFail, ReasonHTTP3xx
		}
		return false, VerdictWarn, ReasonHTTP3xx

	case status == 401 || status == 403:
		code := ReasonHTTP401
		if status == 403 {
			code = ReasonHTTP403
		}
		if exp == "strict" || exp == "3xx" {
			return false, VerdictFail, code
		}
		return false, VerdictWarn, code

	case status >= 500:
		return false, VerdictFail, ReasonHTTP5xx

	default:
		return false, VerdictFail, ReasonHTTPStatus
	}
}

func evaluateHTTPError(t Target, err error) (reason, level, detail string) {
	exp := strings.ToLower(t.Expect)
	detail = "请求失败：" + errText(err)
	if strings.Contains(err.Error(), "重定向") {
		if exp == "3xx" || exp == "strict" || isNumericExpect(exp) {
			return ReasonHTTP3xx, VerdictFail, detail
		}
		return ReasonHTTP3xx, VerdictWarn, detail
	}
	if exp == "any" {
		return ReasonHTTPNoResponse, VerdictWarn, detail
	}
	return ReasonHTTPError, VerdictFail, detail
}
