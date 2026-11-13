package main

import (
	"fmt"
	"net"
	"strconv"
	"strings"
)

type color int

const (
	colorNone color = iota
	colorDefault
	colorHeader
	colorPass
	colorWarn
	colorFail
	colorDim
)

// 控制台着色用不可见标记承载：渲染层返回纯文本，写入控制台时再按标记切换颜色。
const (
	markStart = 0x01
	markEnd   = 0x02
)

func colorVerdict(v string) string {
	code := byte('H')
	switch v {
	case VerdictPass:
		code = 'P'
	case VerdictWarn:
		code = 'W'
	case VerdictFail:
		code = 'F'
	}
	return string([]byte{markStart, code}) + v + string([]byte{markEnd})
}

// colorDim 是灰色标记，用于「不适用」「跳过」这类中性结论。
func dimText(s string) string {
	return string([]byte{markStart, 'D'}) + s + string([]byte{markEnd})
}

func stripColorMarks(s string) string {
	s = strings.ReplaceAll(s, string([]byte{markStart, 'P'}), "")
	s = strings.ReplaceAll(s, string([]byte{markStart, 'W'}), "")
	s = strings.ReplaceAll(s, string([]byte{markStart, 'F'}), "")
	s = strings.ReplaceAll(s, string([]byte{markStart, 'H'}), "")
	s = strings.ReplaceAll(s, string([]byte{markStart, 'D'}), "")
	return strings.ReplaceAll(s, string([]byte{markEnd}), "")
}

// writeColorized 把带标记的文本写给控制台，逐段切换颜色。
func writeColorized(s string) {
	var buf strings.Builder
	flush := func() {
		if buf.Len() > 0 {
			consoleWrite(buf.String())
			buf.Reset()
		}
	}
	colorOn := false
	for i := 0; i < len(s); i++ {
		switch {
		case s[i] == markStart && i+1 < len(s):
			flush()
			switch s[i+1] {
			case 'P':
				consoleColor(colorPass)
			case 'W':
				consoleColor(colorWarn)
			case 'F':
				consoleColor(colorFail)
			case 'D':
				consoleColor(colorDim)
			default:
				consoleColor(colorHeader)
			}
			colorOn = true
			i++
		case s[i] == markEnd && colorOn:
			flush()
			consoleReset()
			colorOn = false
		default:
			buf.WriteByte(s[i])
		}
	}
	flush()
	if colorOn {
		consoleReset()
	}
}

func runeWidth(r rune) int {
	switch {
	case r == 0:
		return 0
	case r < 32:
		return 0
	case r >= 0x1100 && r <= 0x115F,
		r >= 0x2E80 && r <= 0xA4CF,
		r >= 0xAC00 && r <= 0xD7A3,
		r >= 0xF900 && r <= 0xFAFF,
		r >= 0xFE30 && r <= 0xFE4F,
		r >= 0xFF00 && r <= 0xFF60,
		r >= 0xFFE0 && r <= 0xFFE6,
		r >= 0x20000 && r <= 0x3FFFD:
		return 2
	}
	return 1
}

func displayWidth(s string) int {
	w := 0
	for _, r := range s {
		w += runeWidth(r)
	}
	return w
}

func truncateDisplay(s string, width int) string {
	if displayWidth(s) <= width {
		return s
	}
	var b strings.Builder
	w := 0
	for _, r := range s {
		rw := runeWidth(r)
		if w+rw > width-1 {
			break
		}
		b.WriteRune(r)
		w += rw
	}
	b.WriteString("…")
	return b.String()
}

func padRight(s string, width int) string {
	// 着色标记不是可见字符，按去标记后的宽度对齐。
	w := displayWidth(stripColorMarks(s))
	if w >= width {
		return s
	}
	return s + strings.Repeat(" ", width-w)
}

func shortEndpoint(t Target) string {
	return t.Scheme + " " + net.JoinHostPort(t.Host, strconv.Itoa(t.Port))
}

// renderConsole 渲染一整屏报告。返回文本含着色标记，写控制台前由 writeColorized 消费。
func renderConsole(meta ReportMeta, source string, total, enabled int, opt Options, results []Result, local *LocalTLS, sugs []Suggestion, verbose bool) string {
	if local == nil {
		local = &LocalTLS{Conclusion: "无法判定"}
	}
	var b strings.Builder

	b.WriteString(colorVerdict("IIMS 联通性检测") + "  netcheck v" + meta.Version + "\n")
	b.WriteString(fmt.Sprintf("检测时间 %s    总耗时 %s\n",
		meta.StartedAt.Format("2006-01-02 15:04:05"), durationText(meta.Elapsed)))
	b.WriteString(fmt.Sprintf("本机 %s    计算机名 %s    出口 IP %s\n",
		local.osText(), meta.Machine, meta.EgressIP))
	b.WriteString(fmt.Sprintf("目标清单 %s（%d 条，启用 %d 条）    超时 %s / 重试 %d 次 / 并发 %d\n",
		source, total, enabled, durationText(opt.Timeout), opt.Retry, opt.Concurrency))
	b.WriteString("\n")

	b.WriteString(padRight("#", 2) + " " + padRight("名称", 20) + " " + padRight("地址", 36) + " " +
		padRight("结论", 4) + " " + "耗时\n")
	b.WriteString(strings.Repeat("-", 79) + "\n")
	for i, r := range results {
		line := fmt.Sprintf("%s %s %s %s %s\n",
			padRight(strconv.Itoa(i+1), 2),
			padRight(truncateDisplay(r.Target.Name, 20), 20),
			padRight(truncateDisplay(shortEndpoint(r.Target), 36), 36),
			padRight(colorVerdict(r.Verdict), 4),
			durationText(r.Elapsed))
		b.WriteString(line)
	}

	var details []string
	for _, r := range results {
		if r.Verdict == VerdictPass && !verbose {
			continue
		}
		details = append(details, renderDetail(r, verbose)...)
	}
	if len(details) > 0 {
		b.WriteString("\n")
		for _, line := range details {
			b.WriteString(line)
		}
	}

	s := summarize(results)
	b.WriteString("\n汇总：")
	b.WriteString(colorVerdict("PASS") + fmt.Sprintf(" %d    ", s.Pass))
	b.WriteString(colorVerdict("WARN") + fmt.Sprintf(" %d    ", s.Warn))
	b.WriteString(colorVerdict("FAIL") + fmt.Sprintf(" %d", s.Fail))
	b.WriteString(fmt.Sprintf("    总耗时 %s\n", durationText(meta.Elapsed)))

	b.WriteString("\n本机 TLS 1.2：" + localConclusionMarkup(local) + "\n")
	for _, n := range local.Notes {
		b.WriteString("  - " + n + "\n")
	}
	if local.ProbeDetail != "" {
		b.WriteString("  - 系统栈实测：" + local.ProbeDetail + "\n")
	}
	for _, rs := range local.Reasons {
		b.WriteString("  ! " + rs.Text + "\n")
	}

	if len(sugs) > 0 {
		b.WriteString("\n处置建议：" + "\n")
		for _, s := range sugs {
			b.WriteString("  [" + s.Code + "] " + s.Text + "\n")
		}
	}
	return b.String()
}

func localConclusionMarkup(l *LocalTLS) string {
	switch l.Conclusion {
	case "已启用":
		return colorVerdict("已启用")
	case "未启用":
		return colorVerdict("未启用")
	case "不适用":
		return dimText("不适用")
	default:
		return colorVerdict("无法判定")
	}
}

func renderDetail(r Result, verbose bool) []string {
	var out []string
	head := fmt.Sprintf("  %s [%s] %s\n", colorVerdict(r.Verdict), r.Target.Name, r.Target.Endpoint())
	out = append(out, head)
	for _, rs := range r.Reasons {
		out = append(out, "     "+rs.Text+"\n")
	}
	for _, n := range r.Notes {
		out = append(out, "     提示："+n+"\n")
	}
	if verbose {
		for _, pair := range []struct {
			name string
			l    Layer
		}{
			{"DNS", r.DNS}, {"TCP", r.TCP}, {"TLS", r.TLS}, {"TLS1.2", r.TLS12}, {"TLS1.0", r.TLS10}, {"HTTP", r.HTTP},
		} {
			if !pair.l.Attempted {
				continue
			}
			state := "失败"
			if pair.l.OK {
				state = "通过"
			}
			out = append(out, fmt.Sprintf("     %-7s %s %s\n", pair.name, state, pair.l.Detail))
		}
	}
	return out
}

// renderLocalTLS 只输出本机 TLS 1.2 一节，供 --local-tls 使用。
func renderLocalTLS(local *LocalTLS) string {
	if local == nil {
		local = &LocalTLS{Conclusion: "无法判定"}
	}
	var b strings.Builder
	b.WriteString(colorVerdict("IIMS 本机 TLS 1.2 检测") + "  netcheck v" + version + "\n")
	b.WriteString("系统：" + local.osText() + "（只读检测，未修改任何设置）\n")
	b.WriteString("结论：" + localConclusionMarkup(local) + "\n")
	for _, n := range local.Notes {
		b.WriteString("  - " + n + "\n")
	}
	if local.ProbeDetail != "" {
		b.WriteString("  - 系统栈实测：" + local.ProbeDetail + "\n")
	}
	for _, rs := range local.Reasons {
		b.WriteString("  ! " + rs.Text + "\n")
		b.WriteString("    处置：" + suggestionFor(rs.Code) + "\n")
	}
	switch {
	case local.Conclusion == "已启用" && local.Platform == "darwin":
		b.WriteString("  系统栈可协商 TLS 1.2，无需调整。\n")
	case local.Conclusion == "已启用":
		b.WriteString("  IE 与系统栈均可协商 TLS 1.2，无需调整。\n")
	}
	return b.String()
}

// renderProgress 是并发检测时的进度行，每个目标完成即输出一行。
func renderProgress(done, total int, r Result) string {
	return fmt.Sprintf("[%d/%d] %s %s\n",
		done, total,
		padRight(truncateDisplay(r.Target.Name, 20), 20),
		colorVerdict(r.Verdict))
}
