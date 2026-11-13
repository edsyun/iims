package main

import (
	"bytes"
	"encoding/csv"
	"fmt"
	"strconv"
	"strings"
	"time"
)

// buildCSV 输出 UTF-8 BOM + CRLF 的 CSV：Win7 的 Excel 双击打开中文不乱码。
func buildCSV(results []Result) ([]byte, error) {
	var buf bytes.Buffer
	buf.WriteString("\ufeff")
	w := csv.NewWriter(&buf)
	w.UseCRLF = true

	head := []string{
		"名称", "分组", "协议", "地址", "端口", "路径", "预期",
		"结论", "耗时ms", "DNS", "TCP", "TLS", "HTTP",
		"证书CN", "证书剩余天数", "证书状态", "原因码", "说明", "最终URL",
	}
	if err := w.Write(head); err != nil {
		return nil, err
	}
	for _, r := range results {
		certCN, certDays, certState := "", "", ""
		if r.Cert != nil {
			certCN = r.Cert.CN
			certDays = strconv.Itoa(r.Cert.DaysLeft)
			if r.Cert.ChainErr != "" {
				certState = r.Cert.ChainErr
			} else if r.Cert.ChainReason == "" {
				certState = "链受信"
			}
		}
		row := []string{
			r.Target.Name,
			r.Target.Group,
			r.Target.Scheme,
			r.Target.Host,
			strconv.Itoa(r.Target.Port),
			r.Target.Path,
			r.Target.Expect,
			r.Verdict,
			strconv.FormatInt(r.Elapsed.Milliseconds(), 10),
			layerCell(r.DNS),
			layerCell(r.TCP),
			layerCell(r.TLS),
			layerCell(r.HTTP),
			certCN,
			certDays,
			certState,
			r.reasonCodes(),
			strings.Join(r.Notes, "；"),
			r.FinalURL,
		}
		for i := range row {
			row[i] = sanitizeCell(row[i])
		}
		if err := w.Write(row); err != nil {
			return nil, err
		}
	}
	w.Flush()
	if err := w.Error(); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

func layerCell(l Layer) string {
	if !l.Attempted {
		return ""
	}
	state := "失败"
	if l.OK {
		state = "通过"
	}
	return state + "：" + l.Detail
}

// sanitizeCell 去掉换行并把超长文本截断，避免撑坏 Excel 单元格。
func sanitizeCell(s string) string {
	s = strings.ReplaceAll(s, "\r", " ")
	s = strings.ReplaceAll(s, "\n", " ")
	s = strings.TrimSpace(s)
	rs := []rune(s)
	if len(rs) > 300 {
		s = string(rs[:300]) + "…"
	}
	return s
}

func csvFileName(prefix string, at time.Time) string {
	return fmt.Sprintf("%s-%s.csv", prefix, at.Format("20060102-150405"))
}
