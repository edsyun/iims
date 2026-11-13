package main

import (
	"fmt"
	"strings"
)

// buildCopyText 生成「一键复制」的纯文本：一段能直接贴进工单 / 飞书群的完整结论。
// 换行统一 \n，写剪贴板时再转 \r\n。
func buildCopyText(meta ReportMeta, source string, total, enabled int, results []Result, local *LocalTLS, sugs []Suggestion) string {
	var b strings.Builder
	s := summarize(results)

	b.WriteString("IIMS 联通性检测结果  netcheck v" + meta.Version + "\n")
	b.WriteString(fmt.Sprintf("检测时间：%s    总耗时：%s\n",
		meta.StartedAt.Format("2006-01-02 15:04:05"), durationText(meta.Elapsed)))
	b.WriteString(fmt.Sprintf("本机：%s    计算机名：%s    出口 IP：%s\n",
		local.osText(), meta.Machine, meta.EgressIP))
	b.WriteString(fmt.Sprintf("目标清单：%s（%d 条，启用 %d 条）\n", source, total, enabled))
	b.WriteString(fmt.Sprintf("汇总：PASS %d / WARN %d / FAIL %d\n", s.Pass, s.Warn, s.Fail))

	for _, r := range results {
		b.WriteString("\n")
		b.WriteString(fmt.Sprintf("[%s] %s  %s  %s\n", r.Verdict, r.Target.Name, r.Target.Endpoint(), durationText(r.Elapsed)))
		b.WriteString("  证据：" + r.keyEvidence() + "\n")
		if r.Cert != nil {
			b.WriteString("  证书：" + certText(r.Cert) + "\n")
		}
		for _, rs := range r.Reasons {
			b.WriteString("  原因：" + rs.Text + "\n")
		}
		for _, n := range r.Notes {
			b.WriteString("  提示：" + n + "\n")
		}
	}

	b.WriteString("\n本机 TLS 1.2：" + local.tlsSummary() + "\n")
	for _, n := range local.Notes {
		b.WriteString("  - " + n + "\n")
	}
	if local.ProbeDetail != "" {
		b.WriteString("  - 系统栈实测：" + local.ProbeDetail + "\n")
	}

	if len(sugs) > 0 {
		b.WriteString("\n处置建议：\n")
		for _, sg := range sugs {
			b.WriteString("  [" + sg.Code + "] " + sg.Text + "\n")
		}
	}
	return b.String()
}

func certText(c *CertInfo) string {
	var parts []string
	if c.CN != "" {
		parts = append(parts, "CN="+c.CN)
	}
	if c.Issuer != "" {
		parts = append(parts, "颁发者="+c.Issuer)
	}
	if c.DaysLeft < 0 {
		parts = append(parts, fmt.Sprintf("已过期 %d 天", -c.DaysLeft))
	} else {
		parts = append(parts, fmt.Sprintf("剩余 %d 天", c.DaysLeft))
	}
	if c.NotAfter.IsZero() == false {
		parts = append(parts, "到期="+c.NotAfter.Format("2006-01-02"))
	}
	if c.ChainErr != "" {
		parts = append(parts, "链异常："+c.ChainErr)
	} else {
		parts = append(parts, "链受信")
	}
	if len(c.SANs) > 0 {
		parts = append(parts, "SAN="+sanText(c.SANs))
	}
	return strings.Join(parts, " | ")
}

// toCRLF 给记事本、剪贴板与 CSV 用。
func toCRLF(s string) string {
	s = strings.ReplaceAll(s, "\r\n", "\n")
	s = strings.ReplaceAll(s, "\r", "\n")
	return strings.ReplaceAll(s, "\n", "\r\n")
}
