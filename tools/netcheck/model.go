package main

import (
	"fmt"
	"net"
	"sort"
	"strconv"
	"strings"
	"time"
)

const (
	VerdictPass = "PASS"
	VerdictWarn = "WARN"
	VerdictFail = "FAIL"
)

// 原因码：控制台、HTML、CSV、JSON 与复制摘要共用同一套。
const (
	ReasonDNSFail          = "DNS_FAIL"
	ReasonTCPTimeout       = "TCP_TIMEOUT"
	ReasonTCPRefused       = "TCP_REFUSED"
	ReasonTCPError         = "TCP_ERROR"
	ReasonTLSHandshake     = "TLS_HANDSHAKE"
	ReasonTLS12Unsupported = "TLS12_UNSUPPORTED"
	ReasonCertChain        = "CERT_CHAIN"
	ReasonCertName         = "CERT_NAME"
	ReasonCertExpired      = "CERT_EXPIRED"
	ReasonCertExpiring     = "CERT_EXPIRING"
	ReasonHTTP3xx          = "HTTP_3XX"
	ReasonHTTP401          = "HTTP_401"
	ReasonHTTP403          = "HTTP_403"
	ReasonHTTP5xx          = "HTTP_5XX"
	ReasonHTTPStatus       = "HTTP_STATUS"
	ReasonHTTPNoResponse   = "HTTP_NO_RESPONSE"
	ReasonHTTPError        = "HTTP_ERROR"
	ReasonLocalTLS12Off    = "LOCAL_TLS12_OFF"
	ReasonSystemTLSFail    = "SYSTEM_TLS12_FAIL"
)

var reasonText = map[string]string{
	ReasonDNSFail:          "域名解析失败",
	ReasonTCPTimeout:       "TCP 连接超时",
	ReasonTCPRefused:       "TCP 连接被拒绝",
	ReasonTCPError:         "TCP 连接失败",
	ReasonTLSHandshake:     "TLS 握手失败",
	ReasonTLS12Unsupported: "服务端不支持 TLS 1.2",
	ReasonCertChain:        "证书链不受信",
	ReasonCertName:         "证书名称不匹配",
	ReasonCertExpired:      "证书已过期",
	ReasonCertExpiring:     "证书即将到期",
	ReasonHTTP3xx:          "HTTP 重定向未完成",
	ReasonHTTP401:          "HTTP 401 需要认证",
	ReasonHTTP403:          "HTTP 403 访问被拒绝",
	ReasonHTTP5xx:          "HTTP 5xx 服务端错误",
	ReasonHTTPStatus:       "HTTP 状态码不符合预期",
	ReasonHTTPNoResponse:   "端口通但无 HTTP 响应",
	ReasonHTTPError:        "HTTP 请求失败",
	ReasonLocalTLS12Off:    "本机未启用 TLS 1.2",
	ReasonSystemTLSFail:    "本机系统 TLS 栈无法协商 TLS 1.2",
}

// 处置建议：只给失败项展示，避免报告里堆砌无效信息。
var reasonSuggestion = map[string]string{
	ReasonDNSFail:          "检查域名拼写、DNS 服务器与 VPN 是否连通。",
	ReasonTCPTimeout:       "检查网络路由、防火墙策略与目标端口是否放行。",
	ReasonTCPRefused:       "对端端口未监听或被拒绝，确认服务已启动且端口正确。",
	ReasonTCPError:         "检查本机网络、代理与安全软件是否拦截。",
	ReasonTLSHandshake:     "确认服务端 TLS 版本与加密套件；Win7 可能不支持现代套件。",
	ReasonTLS12Unsupported: "服务端未启用 TLS 1.2，存在兼容与安全风险，建议服务端开启。",
	ReasonCertChain:        "检查根证书/中间证书是否完整，以及本机根证书库是否过旧（Win7 需 KB4474419）。",
	ReasonCertName:         "证书 SAN 未包含该域名/IP，浏览器会告警，建议重签或使用正确域名。",
	ReasonCertExpired:      "证书已过期，需尽快更换。",
	ReasonCertExpiring:     "证书即将到期，安排续期并确认自动更新。",
	ReasonHTTP3xx:          "重定向未完成，检查跳转目标与登录网关配置。",
	ReasonHTTP401:          "页面需要认证，确认账号、SSO 网关或访问策略。",
	ReasonHTTP403:          "访问被拒绝，检查 ACL、WAF 或来源 IP 白名单。",
	ReasonHTTP5xx:          "服务端错误，查看应用日志与后端依赖。",
	ReasonHTTPStatus:       "状态码与预期不符，确认路径与期望值配置。",
	ReasonHTTPNoResponse:   "端口通但无 HTTP 响应，确认该端口确实是 HTTP 服务。",
	ReasonHTTPError:        "HTTP 请求失败，结合 DNS/TCP 结果定位。",
	ReasonLocalTLS12Off:    "在 IE「Internet 选项 → 高级」勾选 TLS 1.2，并确认已安装 KB3140245。",
	ReasonSystemTLSFail:    "本机系统 TLS 栈无法协商 TLS 1.2，检查系统补丁与加密套件策略（Windows 还需确认 Schannel 未禁用 TLS 1.2）。",
}

// Target 是一条检测目标。CSV 的列与字段同名，便于填写与排查。
type Target struct {
	Name       string
	Group      string
	Host       string
	Port       int
	Scheme     string // https / http / tls
	Path       string
	Expect     string // any / 2xx / 3xx / strict / 具体状态码
	SNI        string
	HostHeader string
	Enabled    bool
}

// Endpoint 返回展示用地址：HTTP(S) 用完整 URL，tls 用 host:port。
func (t Target) Endpoint() string {
	if t.Scheme == "https" || t.Scheme == "http" {
		return targetURL(t)
	}
	return net.JoinHostPort(t.Host, strconv.Itoa(t.Port))
}

// Layer 是一层检测结果。OK 只表示该层本身成功；Level 用于把警告/失败带到汇总。
type Layer struct {
	Attempted bool
	OK        bool
	Elapsed   time.Duration
	Detail    string
	Reason    string
	Level     string
}

type Reason struct {
	Code  string
	Level string
	Text  string
}

type CertInfo struct {
	CN          string
	SANs        []string
	Issuer      string
	NotBefore   time.Time
	NotAfter    time.Time
	DaysLeft    int
	ChainReason string // CERT_CHAIN / CERT_NAME / CERT_EXPIRED
	ChainErr    string
}

type Hop struct {
	URL    string
	Status int
}

type Result struct {
	Target   Target
	DNS      Layer
	TCP      Layer
	TLS      Layer
	TLS12    Layer
	TLS10    Layer
	HTTP     Layer
	Cert     *CertInfo
	Hops     []Hop
	FinalURL string
	Reasons  []Reason
	Notes    []string
	Verdict  string
	Elapsed  time.Duration
}

func (r *Result) addReason(code, level, detail string) {
	text := reasonText[code]
	if text == "" {
		text = code
	}
	if detail != "" {
		text = text + "：" + detail
	}
	r.Reasons = append(r.Reasons, Reason{Code: code, Level: level, Text: text})
}

func (r *Result) note(s string) {
	if s != "" {
		r.Notes = append(r.Notes, s)
	}
}

func (r *Result) finalize() {
	r.Verdict = VerdictPass
	for _, rs := range r.Reasons {
		if rs.Level == VerdictFail {
			r.Verdict = VerdictFail
			return
		}
	}
	for _, rs := range r.Reasons {
		if rs.Level == VerdictWarn {
			r.Verdict = VerdictWarn
			return
		}
	}
}

func (r *Result) reasonCodes() string {
	seen := map[string]bool{}
	var codes []string
	for _, rs := range r.Reasons {
		if seen[rs.Code] {
			continue
		}
		seen[rs.Code] = true
		codes = append(codes, rs.Code)
	}
	if len(codes) == 0 {
		return "-"
	}
	return strings.Join(codes, ",")
}

// keyEvidence 给一键复制用：只保留最短的事实，避免整段日志。
func (r *Result) keyEvidence() string {
	var parts []string
	for _, l := range []Layer{r.DNS, r.TCP, r.TLS, r.HTTP} {
		if l.Attempted && l.Detail != "" {
			parts = append(parts, l.Detail)
		}
	}
	s := strings.Join(parts, " | ")
	s = strings.ReplaceAll(s, "|", "/")
	s = strings.ReplaceAll(s, "\r", " ")
	s = strings.ReplaceAll(s, "\n", " ")
	rs := []rune(s)
	if len(rs) > 240 {
		s = string(rs[:240]) + "…"
	}
	if s == "" {
		return "-"
	}
	return s
}

type Summary struct {
	Pass int `json:"pass"`
	Warn int `json:"warn"`
	Fail int `json:"fail"`
}

func summarize(results []Result) Summary {
	var s Summary
	for _, r := range results {
		switch r.Verdict {
		case VerdictFail:
			s.Fail++
		case VerdictWarn:
			s.Warn++
		default:
			s.Pass++
		}
	}
	return s
}

// sortResults 把失败置顶，其次警告，最后通过；同级保持原始顺序。
func sortResults(results []Result) {
	rank := map[string]int{VerdictFail: 0, VerdictWarn: 1, VerdictPass: 2}
	sort.SliceStable(results, func(i, j int) bool {
		return rank[results[i].Verdict] < rank[results[j].Verdict]
	})
}

type ReportMeta struct {
	Version   string
	StartedAt time.Time
	Machine   string
	OS        string
	EgressIP  string
	Elapsed   time.Duration
}

type Suggestion struct {
	Code string
	Text string
}

func collectSuggestions(results []Result, local *LocalTLS) []Suggestion {
	seen := map[string]bool{}
	var out []Suggestion
	add := func(code string) {
		if code == "" || seen[code] {
			return
		}
		seen[code] = true
		if text := reasonSuggestion[code]; text != "" {
			out = append(out, Suggestion{Code: code, Text: text})
		}
	}
	for _, r := range results {
		for _, rs := range r.Reasons {
			add(rs.Code)
		}
	}
	if local != nil {
		for _, rs := range local.Reasons {
			add(rs.Code)
		}
	}
	return out
}

func suggestionFor(code string) string {
	return reasonSuggestion[code]
}

func durationText(d time.Duration) string {
	if d < time.Millisecond {
		return "<1ms"
	}
	if d < time.Second {
		return fmt.Sprintf("%dms", d.Milliseconds())
	}
	return fmt.Sprintf("%.2fs", d.Seconds())
}

func errText(err error) string {
	if err == nil {
		return "未知错误"
	}
	s := strings.ReplaceAll(err.Error(), "\r", " ")
	s = strings.ReplaceAll(s, "\n", " ")
	rs := []rune(s)
	if len(rs) > 160 {
		s = string(rs[:160]) + "…"
	}
	return s
}

func uniqueStrings(in []string) []string {
	seen := map[string]bool{}
	var out []string
	for _, s := range in {
		if s == "" || seen[s] {
			continue
		}
		seen[s] = true
		out = append(out, s)
	}
	return out
}
