package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"testing"
	"time"
)

func splitServerURL(t *testing.T, raw string) (string, int) {
	t.Helper()
	u, err := url.Parse(raw)
	if err != nil {
		t.Fatalf("解析测试服务地址失败：%v", err)
	}
	port, err := strconv.Atoi(u.Port())
	if err != nil {
		t.Fatalf("测试服务端口异常：%v", err)
	}
	return u.Hostname(), port
}

func testOptions() Options {
	return Options{Timeout: 2 * time.Second, Retry: 0, Concurrency: 1, CertMinDays: 7}
}

func TestCheckTargetStatusSemantics(t *testing.T) {
	cases := []struct {
		name   string
		expect string
		status int
		want   string
	}{
		{"链路通遇到 403", "any", 403, VerdictPass},
		{"2xx 遇到 403", "2xx", 403, VerdictWarn},
		{"strict 遇到 403", "strict", 403, VerdictFail},
		{"2xx 遇到 500", "2xx", 500, VerdictFail},
		{"3xx 遇到 302", "3xx", 302, VerdictPass},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			status := c.status
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(status)
			}))
			defer srv.Close()
			host, port := splitServerURL(t, srv.URL)
			r := checkTarget(Target{
				Name: "t", Group: "测试", Host: host, Port: port,
				Scheme: "http", Path: "/", Expect: c.expect, Enabled: true,
			}, testOptions())
			if r.Verdict != c.want {
				t.Fatalf("want %s，实际 %s（原因 %s）", c.want, r.Verdict, r.reasonCodes())
			}
		})
	}
}

func TestCheckTargetTCPRefused(t *testing.T) {
	l, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("取空闲端口失败：%v", err)
	}
	port := l.Addr().(*net.TCPAddr).Port
	l.Close()

	r := checkTarget(Target{
		Name: "closed", Host: "127.0.0.1", Port: port,
		Scheme: "tls", Enabled: true,
	}, testOptions())
	if r.Verdict != VerdictFail {
		t.Fatalf("关闭端口应判失败，实际 %s", r.Verdict)
	}
	if !r.DNS.OK || r.TCP.OK {
		t.Fatalf("DNS 应通过、TCP 应失败：%+v %+v", r.DNS, r.TCP)
	}
	switch r.TCP.Reason {
	case ReasonTCPRefused, ReasonTCPTimeout, ReasonTCPError:
	default:
		t.Fatalf("TCP 原因码异常：%s", r.TCP.Reason)
	}
}

func TestCheckTargetTLSSelfSignedWarns(t *testing.T) {
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte("ok"))
	}))
	defer srv.Close()
	host, port := splitServerURL(t, srv.URL)

	r := checkTarget(Target{
		Name: "tls", Host: host, Port: port,
		Scheme: "https", Path: "/", Expect: "2xx", Enabled: true,
	}, testOptions())
	if r.Cert == nil {
		t.Fatal("应拿到证书信息")
	}
	if r.Cert.ChainReason != ReasonCertChain {
		t.Fatalf("自签证书应判链不受信，实际 %q（%s）", r.Cert.ChainReason, r.Cert.ChainErr)
	}
	if r.Verdict != VerdictWarn {
		t.Fatalf("证书问题默认只记警告（链路是通的），实际 %s", r.Verdict)
	}
	if !r.TLS12.OK {
		t.Fatal("测试服务应支持 TLS 1.2")
	}
}

func TestCheckTargetCertStrictUpgradesToFail(t *testing.T) {
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
	defer srv.Close()
	host, port := splitServerURL(t, srv.URL)

	opt := testOptions()
	opt.CertStrict = true
	r := checkTarget(Target{
		Name: "tls", Host: host, Port: port,
		Scheme: "https", Path: "/", Expect: "2xx", Enabled: true,
	}, opt)
	if r.Verdict != VerdictFail {
		t.Fatalf("--cert-strict 下证书异常应判失败，实际 %s", r.Verdict)
	}
}

func TestCheckTargetTLS12UnsupportedWarns(t *testing.T) {
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
	srv.TLS = &tls.Config{MinVersion: tls.VersionTLS13}
	srv.StartTLS()
	defer srv.Close()
	host, port := splitServerURL(t, srv.URL)

	r := checkTarget(Target{
		Name: "tls13", Host: host, Port: port,
		Scheme: "https", Path: "/", Expect: "2xx", Enabled: true,
	}, testOptions())
	if r.TLS12.OK {
		t.Fatal("只支持 TLS 1.3 的服务端不应通过 TLS 1.2 探测")
	}
	if r.TLS12.Level != VerdictWarn || r.TLS12.Reason != ReasonTLS12Unsupported {
		t.Fatalf("TLS 1.2 不支持应记警告，实际 %s/%s", r.TLS12.Level, r.TLS12.Reason)
	}
	if !containsCode(r, ReasonTLS12Unsupported) {
		t.Fatalf("原因码里应包含 TLS12_UNSUPPORTED：%s", r.reasonCodes())
	}
	if r.Verdict != VerdictWarn {
		t.Fatalf("整体应为警告，实际 %s", r.Verdict)
	}
}

func TestCheckTargetHTTPRedirectChainRecorded(t *testing.T) {
	var srv *httptest.Server
	mux := http.NewServeMux()
	mux.HandleFunc("/start", func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, srv.URL+"/final", http.StatusFound)
	})
	mux.HandleFunc("/final", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	srv = httptest.NewServer(mux)
	defer srv.Close()
	host, port := splitServerURL(t, srv.URL)

	r := checkTarget(Target{
		Name: "redir", Host: host, Port: port,
		Scheme: "http", Path: "/start", Expect: "2xx", Enabled: true,
	}, testOptions())
	if r.Verdict != VerdictPass {
		t.Fatalf("跟随重定向后 200 应通过，实际 %s", r.Verdict)
	}
	if len(r.Hops) != 2 || r.Hops[0].Status != http.StatusFound || r.Hops[1].Status != http.StatusOK {
		t.Fatalf("应记录两跳，实际 %+v", r.Hops)
	}
	if !strings.HasSuffix(r.FinalURL, "/final") {
		t.Fatalf("最终 URL 应为 /final，实际 %s", r.FinalURL)
	}
}

func containsCode(r Result, code string) bool {
	for _, rs := range r.Reasons {
		if rs.Code == code {
			return true
		}
	}
	return false
}

// makeLeaf 生成自签证书，供 verifyTLSChain 与「证书过期」用例复用。
func makeLeaf(t *testing.T, notBefore, notAfter time.Time, dnsNames ...string) *x509.Certificate {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatalf("生成私钥失败：%v", err)
	}
	cn := "test"
	if len(dnsNames) > 0 {
		cn = dnsNames[0]
	}
	tpl := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: cn},
		NotBefore:             notBefore,
		NotAfter:              notAfter,
		DNSNames:              dnsNames,
		KeyUsage:              x509.KeyUsageDigitalSignature | x509.KeyUsageKeyEncipherment,
		ExtKeyUsage:           []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		BasicConstraintsValid: true,
	}
	der, err := x509.CreateCertificate(rand.Reader, tpl, tpl, &key.PublicKey, key)
	if err != nil {
		t.Fatalf("签发测试证书失败：%v", err)
	}
	leaf, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatalf("解析测试证书失败：%v", err)
	}
	return leaf
}

func TestVerifyTLSChainReasons(t *testing.T) {
	now := time.Now()
	valid := makeLeaf(t, now.Add(-time.Hour), now.Add(30*24*time.Hour), "good.example")

	t.Run("名称不匹配", func(t *testing.T) {
		roots := x509.NewCertPool()
		roots.AddCert(valid)
		cert := &CertInfo{}
		verifyTLSChain(cert, valid, nil, "bad.example", roots)
		if cert.ChainReason != ReasonCertName {
			t.Fatalf("应为 CERT_NAME，实际 %q（%s）", cert.ChainReason, cert.ChainErr)
		}
	})

	t.Run("证书已过期", func(t *testing.T) {
		expired := makeLeaf(t, now.Add(-48*time.Hour), now.Add(-24*time.Hour), "good.example")
		roots := x509.NewCertPool()
		roots.AddCert(expired)
		cert := &CertInfo{}
		verifyTLSChain(cert, expired, nil, "good.example", roots)
		if cert.ChainReason != ReasonCertExpired {
			t.Fatalf("应为 CERT_EXPIRED，实际 %q（%s）", cert.ChainReason, cert.ChainErr)
		}
	})

	t.Run("根证书缺失", func(t *testing.T) {
		roots := x509.NewCertPool() // 空根库
		cert := &CertInfo{}
		verifyTLSChain(cert, valid, nil, "good.example", roots)
		if cert.ChainReason != ReasonCertChain {
			t.Fatalf("应为 CERT_CHAIN，实际 %q（%s）", cert.ChainReason, cert.ChainErr)
		}
	})

	t.Run("链正常", func(t *testing.T) {
		roots := x509.NewCertPool()
		roots.AddCert(valid)
		cert := &CertInfo{}
		verifyTLSChain(cert, valid, nil, "good.example", roots)
		if cert.ChainReason != "" {
			t.Fatalf("应无链错误，实际 %q（%s）", cert.ChainReason, cert.ChainErr)
		}
	})
}
