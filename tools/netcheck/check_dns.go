package main

import (
	"context"
	"fmt"
	"net"
	"strings"
	"time"
)

func checkDNS(t Target, timeout time.Duration, retry int) Layer {
	start := time.Now()
	l := Layer{Attempted: true}
	if ip := net.ParseIP(t.Host); ip != nil {
		l.OK = true
		l.Elapsed = time.Since(start)
		l.Detail = fmt.Sprintf("%s（IP 直连）", t.Host)
		return l
	}

	var lastErr error
	for attempt := 0; attempt <= retry; attempt++ {
		ctx, cancel := context.WithTimeout(context.Background(), timeout)
		ips, err := net.DefaultResolver.LookupHost(ctx, t.Host)
		cancel()
		if err == nil && len(ips) == 0 {
			err = fmt.Errorf("解析结果为空")
		}
		if err == nil {
			l.OK = true
			l.Elapsed = time.Since(start)
			l.Detail = fmt.Sprintf("%s（%s）", strings.Join(uniqueStrings(ips), ","), durationText(l.Elapsed))
			return l
		}
		lastErr = err
		if attempt < retry {
			time.Sleep(200 * time.Millisecond)
		}
	}

	l.Elapsed = time.Since(start)
	l.Reason = ReasonDNSFail
	l.Detail = "解析失败：" + errText(lastErr)
	return l
}
