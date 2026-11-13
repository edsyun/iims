package main

import (
	"encoding/json"
	"time"
)

type jsonLayer struct {
	Attempted bool   `json:"attempted"`
	OK        bool   `json:"ok"`
	ElapsedMS int64  `json:"elapsed_ms"`
	Detail    string `json:"detail,omitempty"`
	Reason    string `json:"reason,omitempty"`
	Level     string `json:"level,omitempty"`
}

type jsonCert struct {
	CN        string   `json:"cn"`
	SANs      []string `json:"sans,omitempty"`
	Issuer    string   `json:"issuer"`
	NotBefore string   `json:"not_before"`
	NotAfter  string   `json:"not_after"`
	DaysLeft  int      `json:"days_left"`
	ChainErr  string   `json:"chain_error,omitempty"`
}

type jsonTarget struct {
	Name      string    `json:"name"`
	Group     string    `json:"group"`
	Host      string    `json:"host"`
	Port      int       `json:"port"`
	Scheme    string    `json:"scheme"`
	Path      string    `json:"path,omitempty"`
	Expect    string    `json:"expect,omitempty"`
	Verdict   string    `json:"verdict"`
	ElapsedMS int64     `json:"elapsed_ms"`
	DNS       jsonLayer `json:"dns"`
	TCP       jsonLayer `json:"tcp"`
	TLS       jsonLayer `json:"tls"`
	TLS12     jsonLayer `json:"tls12"`
	TLS10     jsonLayer `json:"tls10"`
	HTTP      jsonLayer `json:"http"`
	Cert      *jsonCert `json:"cert,omitempty"`
	Hops      []Hop     `json:"hops,omitempty"`
	FinalURL  string    `json:"final_url,omitempty"`
	Reasons   []Reason  `json:"reasons,omitempty"`
	Notes     []string  `json:"notes,omitempty"`
}

type jsonLocalTLS struct {
	OSName          string   `json:"os_name"`
	OSVersion       string   `json:"os_version"`
	Arch            string   `json:"arch"`
	Platform        string   `json:"platform,omitempty"`
	Conclusion      string   `json:"conclusion"`
	ProbeState      string   `json:"probe_state"`
	ProbeDetail     string   `json:"probe_detail,omitempty"`
	SecureProtocols string   `json:"secure_protocols,omitempty"`
	WinHTTPDefault  string   `json:"winhttp_default,omitempty"`
	SchannelTLS12   string   `json:"schannel_tls12"`
	Notes           []string `json:"notes,omitempty"`
	Reasons         []Reason `json:"reasons,omitempty"`
}

type jsonReport struct {
	Tool        string        `json:"tool"`
	Version     string        `json:"version"`
	StartedAt   string        `json:"started_at"`
	ElapsedMS   int64         `json:"elapsed_ms"`
	Machine     string        `json:"machine"`
	EgressIP    string        `json:"egress_ip"`
	Source      string        `json:"target_source"`
	Total       int           `json:"target_total"`
	Enabled     int           `json:"target_enabled"`
	Summary     Summary       `json:"summary"`
	Targets     []jsonTarget  `json:"targets"`
	LocalTLS    *jsonLocalTLS `json:"local_tls"`
	Suggestions []Suggestion  `json:"suggestions,omitempty"`
}

func toJSONLayer(l Layer) jsonLayer {
	return jsonLayer{
		Attempted: l.Attempted,
		OK:        l.OK,
		ElapsedMS: l.Elapsed.Milliseconds(),
		Detail:    l.Detail,
		Reason:    l.Reason,
		Level:     l.Level,
	}
}

func buildJSON(meta ReportMeta, source string, total, enabled int, results []Result, local *LocalTLS, sugs []Suggestion) ([]byte, error) {
	rep := jsonReport{
		Tool:        "iims-netcheck",
		Version:     meta.Version,
		StartedAt:   meta.StartedAt.Format(time.RFC3339),
		ElapsedMS:   meta.Elapsed.Milliseconds(),
		Machine:     meta.Machine,
		EgressIP:    meta.EgressIP,
		Source:      source,
		Total:       total,
		Enabled:     enabled,
		Summary:     summarize(results),
		Suggestions: sugs,
	}
	for _, r := range results {
		jt := jsonTarget{
			Name:      r.Target.Name,
			Group:     r.Target.Group,
			Host:      r.Target.Host,
			Port:      r.Target.Port,
			Scheme:    r.Target.Scheme,
			Path:      r.Target.Path,
			Expect:    r.Target.Expect,
			Verdict:   r.Verdict,
			ElapsedMS: r.Elapsed.Milliseconds(),
			DNS:       toJSONLayer(r.DNS),
			TCP:       toJSONLayer(r.TCP),
			TLS:       toJSONLayer(r.TLS),
			TLS12:     toJSONLayer(r.TLS12),
			TLS10:     toJSONLayer(r.TLS10),
			HTTP:      toJSONLayer(r.HTTP),
			Hops:      r.Hops,
			FinalURL:  r.FinalURL,
			Reasons:   r.Reasons,
			Notes:     r.Notes,
		}
		if r.Cert != nil {
			jt.Cert = &jsonCert{
				CN:        r.Cert.CN,
				SANs:      r.Cert.SANs,
				Issuer:    r.Cert.Issuer,
				NotBefore: r.Cert.NotBefore.Format(time.RFC3339),
				NotAfter:  r.Cert.NotAfter.Format(time.RFC3339),
				DaysLeft:  r.Cert.DaysLeft,
				ChainErr:  r.Cert.ChainErr,
			}
		}
		rep.Targets = append(rep.Targets, jt)
	}
	if local != nil {
		rep.LocalTLS = &jsonLocalTLS{
			OSName:        local.OSName,
			OSVersion:     local.OSVersion,
			Arch:          local.Arch,
			Platform:      local.Platform,
			Conclusion:    local.Conclusion,
			ProbeState:    local.ProbeState,
			ProbeDetail:   local.ProbeDetail,
			SchannelTLS12: local.SchannelTLS12,
			Notes:         local.Notes,
			Reasons:       local.Reasons,
		}
		if local.SecureProtocolsOK {
			rep.LocalTLS.SecureProtocols = formatHex(local.SecureProtocols)
		}
		if local.WinHTTPDefaultOK {
			rep.LocalTLS.WinHTTPDefault = formatHex(local.WinHTTPDefault)
		}
	}
	return json.MarshalIndent(rep, "", "  ")
}

func formatHex(v uint32) string {
	const digits = "0123456789abcdef"
	if v == 0 {
		return "0x0"
	}
	var buf [8]byte
	i := len(buf)
	for v > 0 {
		i--
		buf[i] = digits[v&0xf]
		v >>= 4
	}
	return "0x" + string(buf[i:])
}
