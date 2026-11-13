package main

import (
	"fmt"
	"strings"
	"time"
)

// Options 是一次运行的全局参数，由 main 解析后传给每个目标。
type Options struct {
	Timeout     time.Duration
	Retry       int
	Concurrency int
	CertMinDays int
	CertStrict  bool
}

func (o Options) certLevel() string {
	if o.CertStrict {
		return VerdictFail
	}
	return VerdictWarn
}

// checkTarget 按 DNS → TCP → TLS → HTTP 顺序检测，前三层失败即短路：
// 下层拿不到结果时再报一次「HTTP 失败」只会干扰现场判断。
func checkTarget(t Target, opt Options) Result {
	start := time.Now()
	r := Result{Target: t}

	r.DNS = checkDNS(t, opt.Timeout, opt.Retry)
	if !r.DNS.OK {
		r.addReason(r.DNS.Reason, VerdictFail, r.DNS.Detail)
		r.Elapsed = time.Since(start)
		r.finalize()
		return r
	}

	r.TCP = checkTCP(t, opt.Timeout, opt.Retry)
	if !r.TCP.OK {
		r.addReason(r.TCP.Reason, VerdictFail, r.TCP.Detail)
		r.Elapsed = time.Since(start)
		r.finalize()
		return r
	}

	if t.Scheme == "https" || t.Scheme == "tls" {
		out := checkTLS(t, opt.Timeout, opt.Retry)
		r.TLS, r.Cert, r.TLS12, r.TLS10 = out.Layer, out.Cert, out.TLS12, out.TLS10
		if !r.TLS.OK {
			r.addReason(r.TLS.Reason, VerdictFail, r.TLS.Detail)
			r.Elapsed = time.Since(start)
			r.finalize()
			return r
		}
		r.applyCertReasons(opt)
		r.applyTLSVersionNotes()
	}

	if t.Scheme == "https" || t.Scheme == "http" {
		out := checkHTTP(t, opt.Timeout, opt.Retry)
		r.HTTP = out.Layer
		r.Hops = out.Hops
		r.FinalURL = out.FinalURL
		if !r.HTTP.OK && r.HTTP.Level != "" {
			r.addReason(r.HTTP.Reason, r.HTTP.Level, r.HTTP.Detail)
		}
		if len(r.Hops) > 1 {
			r.note(hopText(r.Hops))
		}
	}

	r.Elapsed = time.Since(start)
	r.finalize()
	return r
}

// applyCertReasons 把证书问题降级为 WARN：证书异常时浏览器会拦截，
// 但「链路通不通」和「证书对不对」是两件事，分开报才便于定位。
func (r *Result) applyCertReasons(opt Options) {
	c := r.Cert
	if c == nil {
		return
	}
	level := opt.certLevel()
	if c.ChainReason != "" {
		r.addReason(c.ChainReason, level, c.ChainErr)
	}
	switch {
	case c.DaysLeft < 0:
		// 已过期通常已由链校验报出，这里只在链校验没报时补一条，避免重复。
		if c.ChainReason != ReasonCertExpired {
			r.addReason(ReasonCertExpired, level, fmt.Sprintf("已过期 %d 天", -c.DaysLeft))
		}
	case c.DaysLeft <= opt.CertMinDays:
		r.addReason(ReasonCertExpiring, VerdictWarn,
			fmt.Sprintf("剩余 %d 天（阈值 %d 天）", c.DaysLeft, opt.CertMinDays))
	}
}

func (r *Result) applyTLSVersionNotes() {
	if r.TLS12.Attempted && !r.TLS12.OK {
		r.TLS12.Level = VerdictWarn
		r.TLS12.Reason = ReasonTLS12Unsupported
		r.addReason(ReasonTLS12Unsupported, VerdictWarn, "")
	}
	if r.TLS10.Attempted && r.TLS10.OK {
		r.note("服务端仍接受 TLS 1.0：兼容性可用、安全性偏低，建议服务端关闭。")
	}
}

func hopText(hops []Hop) string {
	parts := make([]string, 0, len(hops))
	for _, h := range hops {
		parts = append(parts, fmt.Sprintf("%d", h.Status))
	}
	return "HTTP 跳转 " + strings.Join(parts, " → ") + "，最终 " + hops[len(hops)-1].URL
}
