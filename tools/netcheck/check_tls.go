package main

import (
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"math"
	"net"
	"strconv"
	"strings"
	"time"
)

type tlsProbeOutcome struct {
	Layer Layer
	Cert  *CertInfo
	TLS12 Layer
	TLS10 Layer
}

func checkTLS(t Target, timeout time.Duration, retry int) tlsProbeOutcome {
	var out tlsProbeOutcome
	addr := net.JoinHostPort(t.Host, strconv.Itoa(t.Port))
	sni := sniFor(t)
	start := time.Now()

	var conn *tls.Conn
	var lastErr error
	for attempt := 0; attempt <= retry; attempt++ {
		dialer := &net.Dialer{Timeout: timeout}
		// 诊断模式：先完成握手拿到证书，再用 x509.Verify 区分链/名称/过期问题。
		cfg := &tls.Config{ServerName: sni, InsecureSkipVerify: true}
		c, err := tls.DialWithDialer(dialer, "tcp", addr, cfg)
		if err == nil {
			conn = c
			break
		}
		lastErr = err
		if attempt < retry {
			time.Sleep(200 * time.Millisecond)
		}
	}
	if conn == nil {
		out.Layer = Layer{
			Attempted: true,
			Elapsed:   time.Since(start),
			Reason:    ReasonTLSHandshake,
			Detail:    "握手失败：" + errText(lastErr),
		}
		return out
	}
	defer conn.Close()

	state := conn.ConnectionState()
	elapsed := time.Since(start)
	cert := &CertInfo{}
	if len(state.PeerCertificates) > 0 {
		leaf := state.PeerCertificates[0]
		cert.CN = leaf.Subject.CommonName
		cert.SANs = leaf.DNSNames
		if len(cert.SANs) == 0 {
			for _, ip := range leaf.IPAddresses {
				cert.SANs = append(cert.SANs, ip.String())
			}
		}
		cert.Issuer = leaf.Issuer.CommonName
		cert.NotBefore = leaf.NotBefore
		cert.NotAfter = leaf.NotAfter
		cert.DaysLeft = int(math.Floor(time.Until(leaf.NotAfter).Hours() / 24))
		verifyTLSChain(cert, leaf, state.PeerCertificates[1:], verifyNameFor(t, sni), nil)
	} else {
		cert.ChainReason = ReasonCertChain
		cert.ChainErr = "服务端未提供证书"
	}

	cn := cert.CN
	if cn == "" {
		cn = "-"
	}
	days := fmt.Sprintf("剩余 %d 天", cert.DaysLeft)
	if cert.DaysLeft < 0 {
		days = fmt.Sprintf("已过期 %d 天", -cert.DaysLeft)
	}
	chain := "链受信"
	if cert.ChainErr != "" {
		chain = "链异常：" + cert.ChainErr
	}
	out.Layer = Layer{
		Attempted: true,
		OK:        true,
		Elapsed:   elapsed,
		Detail: fmt.Sprintf("%s %s | CN=%s | %s | %s",
			tlsVersionName(state.Version), tls.CipherSuiteName(state.CipherSuite), cn, days, chain),
	}
	out.Cert = cert
	out.TLS12 = probeTLSVersion(addr, sni, tls.VersionTLS12, timeout)
	out.TLS10 = probeTLSVersion(addr, sni, tls.VersionTLS10, timeout)
	return out
}

func sniFor(t Target) string {
	if t.SNI != "" {
		return t.SNI
	}
	if net.ParseIP(t.Host) == nil {
		return t.Host
	}
	return ""
}

func verifyNameFor(t Target, sni string) string {
	if sni != "" {
		return sni
	}
	if net.ParseIP(t.Host) == nil {
		return t.Host
	}
	return ""
}

// verifyTLSChain 区分链不受信、名称不匹配与已过期。
// roots 为 nil 时使用系统根证书库（Win7 上 Go 1.20 走 CryptoAPI，能识别企业根）。
func verifyTLSChain(cert *CertInfo, leaf *x509.Certificate, intermediates []*x509.Certificate, verifyName string, roots *x509.CertPool) {
	pool := x509.NewCertPool()
	for _, c := range intermediates {
		pool.AddCert(c)
	}
	// Roots 为 nil 时，Go 1.20 在 Windows 上走 CryptoAPI 系统证书链，
	// 能正确识别企业根证书，同时也能报告根证书缺失/过期。
	opts := x509.VerifyOptions{DNSName: verifyName, Intermediates: pool, Roots: roots}
	if _, err := leaf.Verify(opts); err != nil {
		var hostErr x509.HostnameError
		var invalidErr x509.CertificateInvalidError
		var unknownErr x509.UnknownAuthorityError
		switch {
		case errors.As(err, &hostErr):
			cert.ChainReason = ReasonCertName
			cert.ChainErr = "名称不匹配"
		case errors.As(err, &invalidErr):
			if invalidErr.Reason == x509.Expired {
				cert.ChainReason = ReasonCertExpired
				cert.ChainErr = "证书已过期"
			} else {
				cert.ChainReason = ReasonCertChain
				cert.ChainErr = errText(err)
			}
		case errors.As(err, &unknownErr):
			cert.ChainReason = ReasonCertChain
			cert.ChainErr = "根证书不受信"
		default:
			cert.ChainReason = ReasonCertChain
			cert.ChainErr = errText(err)
		}
	}
}

func probeTLSVersion(addr, sni string, version uint16, timeout time.Duration) Layer {
	start := time.Now()
	cfg := &tls.Config{
		ServerName:         sni,
		InsecureSkipVerify: true,
		MinVersion:         version,
		MaxVersion:         version,
	}
	dialer := &net.Dialer{Timeout: timeout}
	conn, err := tls.DialWithDialer(dialer, "tcp", addr, cfg)
	if err != nil {
		return Layer{
			Attempted: true,
			Elapsed:   time.Since(start),
			Detail:    errText(err),
		}
	}
	conn.Close()
	return Layer{
		Attempted: true,
		OK:        true,
		Elapsed:   time.Since(start),
		Detail:    "握手通过（" + durationText(time.Since(start)) + "）",
	}
}

func tlsVersionName(v uint16) string {
	switch v {
	case tls.VersionTLS10:
		return "TLS1.0"
	case tls.VersionTLS11:
		return "TLS1.1"
	case tls.VersionTLS12:
		return "TLS1.2"
	case tls.VersionTLS13:
		return "TLS1.3"
	default:
		return fmt.Sprintf("TLS(0x%x)", v)
	}
}

func sanText(sans []string) string {
	if len(sans) == 0 {
		return "-"
	}
	if len(sans) > 5 {
		sans = sans[:5]
	}
	return strings.Join(sans, ",")
}
