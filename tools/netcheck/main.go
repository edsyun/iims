package main

import (
	"errors"
	"flag"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode"
)

// version 由构建脚本用 -ldflags "-X main.version=..." 注入。
var version = "0.0.0-dev"

const usageHead = `IIMS 联通性检测工具（单文件，Windows 7 x64 / macOS）

用法：%s [参数]

常用示例：
  %s                       使用内置 12 个目标做一次完整检测
  %s --local-tls           只体检本机 TLS 1.2 支持情况
  %s --targets my.csv      使用自定义目标清单（全量替换内置）
  %s --system-tls-probe    用系统 TLS 栈实测 TLS 1.2（Windows=Schannel / macOS=SecureTransport）
  %s --open-browser        %s

`

func usageText() string {
	exe := programName()
	openDesc := "额外用 IE 打开 4 个应用页面人工确认"
	if runtime.GOOS == "darwin" {
		openDesc = "额外用 Safari 打开 4 个应用页面人工确认"
	}
	return fmt.Sprintf(usageHead, exe, exe, exe, exe, exe, exe, openDesc)
}

// programName 取实际调用的文件名：Windows 下补 .exe，macOS 下就是二进制名。
func programName() string {
	name := filepath.Base(os.Args[0])
	if runtime.GOOS == "windows" && !strings.HasSuffix(strings.ToLower(name), ".exe") {
		name += ".exe"
	}
	return name
}

func main() {
	os.Exit(run(os.Args[1:]))
}

func run(args []string) int {
	fs := flag.NewFlagSet("netcheck", flag.ContinueOnError)
	fs.SetOutput(os.Stdout)
	fs.Usage = func() {
		fmt.Fprint(os.Stdout, usageText())
		fs.PrintDefaults()
	}

	targetsPath := fs.String("targets", "", "目标清单 CSV（存在即全量替换内置清单）")
	timeout := fs.Duration("timeout", 5*time.Second, "单次连接/握手超时，如 5s")
	retry := fs.Int("retry", 1, "失败重试次数（0 表示不重试）")
	concurrency := fs.Int("concurrency", 4, "并发检测数")
	certMinDays := fs.Int("cert-min-days", 7, "证书剩余天数告警阈值")
	certStrict := fs.Bool("cert-strict", false, "证书异常按失败（FAIL）计，默认 WARN")
	outDir := fs.String("out", "", "报告输出目录（默认 exe 所在目录）")
	noCopy := fs.Bool("no-copy", false, "结束后不自动复制结果")
	openBrowser := fs.Bool("open-browser", false, "用系统浏览器（Windows=IE / macOS=Safari）打开 https 目标页面供人工确认")
	openIEAlias := fs.Bool("open-ie", false, "同 --open-browser（兼容旧参数）")
	systemProbeDesc := "用本机 curl 的系统 TLS 栈实测 TLS 1.2（Windows=Schannel / macOS=SecureTransport）"
	systemProbe := fs.Bool("system-tls-probe", false, systemProbeDesc)
	schannelAlias := fs.Bool("schannel-probe", false, "同 --system-tls-probe（兼容旧参数）")
	systemProbeURL := fs.String("system-tls-url", "", "系统栈实测使用的 URL（默认取第一个 https 目标）")
	schannelURL := fs.String("schannel-url", "", "同 --system-tls-url（兼容旧参数）")
	localOnly := fs.Bool("local-tls", false, "只体检本机 TLS 1.2 支持情况")
	verbose := fs.Bool("verbose", false, "输出每一层明细")
	noInteractive := fs.Bool("no-interactive", false, "不进入快捷键交互")
	showVersion := fs.Bool("version", false, "显示版本号")

	if err := fs.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return 0
		}
		return 2
	}
	if *showVersion {
		fmt.Println("netcheck " + version + "（" + runtime.Version() + " / " + runtime.GOOS + "-" + runtime.GOARCH + "）")
		return 0
	}

	// 新旧参数并存：--system-tls-probe / --system-tls-url 是通用名，
	// --schannel-probe / --schannel-url 保留给 Win7 现场的既有习惯。
	probeOn := *systemProbe || *schannelAlias
	probeURL := *systemProbeURL
	if probeURL == "" {
		probeURL = *schannelURL
	}
	openOn := *openBrowser || *openIEAlias

	opt := Options{
		Timeout:     *timeout,
		Retry:       *retry,
		Concurrency: *concurrency,
		CertMinDays: *certMinDays,
		CertStrict:  *certStrict,
	}
	if opt.Timeout <= 0 {
		opt.Timeout = 5 * time.Second
	}
	if opt.Retry < 0 {
		opt.Retry = 0
	}
	if opt.Concurrency < 1 {
		opt.Concurrency = 1
	}
	if opt.CertMinDays < 0 {
		opt.CertMinDays = 0
	}

	explicit := false
	fs.Visit(func(f *flag.Flag) {
		if f.Name == "targets" {
			explicit = true
		}
	})
	path := resolveTargetsPath(*targetsPath, explicit)
	targets, source, err := loadTargets(path, explicit)
	if err != nil {
		fmt.Fprintln(os.Stderr, "错误："+err.Error())
		return 2
	}
	enabled := enabledTargets(targets)

	local := gatherLocalTLS()

	if *localOnly {
		if probeOn {
			out := probeSystemTLS12(pickProbeURL(enabled, probeURL), opt.Timeout)
			local.applyProbe(out.State, out.Detail)
		}
		writeColorized(renderLocalTLS(local))
		waitForExit(*noInteractive)
		return 0
	}

	if probeOn {
		out := probeSystemTLS12(pickProbeURL(enabled, probeURL), opt.Timeout)
		local.applyProbe(out.State, out.Detail)
	}

	started := time.Now()
	machine, _ := os.Hostname()
	meta := ReportMeta{
		Version:   version,
		StartedAt: started,
		Machine:   machine,
		OS:        local.osText(),
		EgressIP:  detectEgressIP(enabled),
	}

	if len(enabled) == 0 {
		fmt.Fprintln(os.Stderr, "错误：没有启用的目标，请检查 targets.csv 的 enabled 列")
		return 2
	}

	writeColorized("\n开始检测 " + strconv.Itoa(len(enabled)) + " 个目标…\n")
	results := checkAll(enabled, opt)
	sortResults(results)
	meta.Elapsed = time.Since(started)

	sugs := collectSuggestions(results, local)
	copyText := buildCopyText(meta, source, len(targets), len(enabled), results, local, sugs)

	dir := *outDir
	if dir == "" {
		dir = defaultOutDir()
	}
	files := writeReports(dir, started, meta, source, len(targets), len(enabled), opt, results, local, sugs, copyText)

	writeColorized(renderConsole(meta, source, len(targets), len(enabled), opt, results, local, sugs, *verbose))

	copied := false
	if !*noCopy {
		if err := copyToClipboard(copyText); err == nil {
			copied = true
		}
	}
	printReportPaths(files, copied)

	if openOn {
		for _, r := range results {
			if shouldOpenInBrowser(r.Target) {
				_ = openURLWithBrowser(r.Target.Endpoint())
			}
		}
	}

	code := 0
	if summarize(results).Fail > 0 {
		code = 1
	}
	interact(files, copyText, *noInteractive)
	return code
}

func checkAll(targets []Target, opt Options) []Result {
	results := make([]Result, len(targets))
	sem := make(chan struct{}, opt.Concurrency)
	var wg sync.WaitGroup
	var done int32
	var mu sync.Mutex
	for i, t := range targets {
		wg.Add(1)
		sem <- struct{}{}
		go func(i int, t Target) {
			defer wg.Done()
			defer func() { <-sem }()
			r := checkTarget(t, opt)
			results[i] = r
			n := atomic.AddInt32(&done, 1)
			line := renderProgress(int(n), len(targets), r)
			mu.Lock()
			writeColorized(line)
			mu.Unlock()
		}(i, t)
	}
	wg.Wait()
	return results
}

// waitForExit 用于双击启动的场景：窗口不立刻关掉，等用户按键再退。
func waitForExit(noInteractive bool) {
	if noInteractive || !interactiveConsole() {
		return
	}
	writeColorized(exitPrompt())
	_, _ = waitKey()
	writeColorized("\n")
}

func interact(files reportFiles, copyText string, noInteractive bool) {
	if noInteractive || !interactiveConsole() {
		return
	}
	for {
		writeColorized(interactPrompt())
		r, ok := waitKey()
		writeColorized("\n")
		if !ok {
			return
		}
		switch unicode.ToLower(r) {
		case 'q', '\r', '\n':
			return
		case 'c':
			if err := copyToClipboard(copyText); err != nil {
				writeColorized("复制失败：" + errText(err) + "（可在报告里点「全选」后 Ctrl+C）\n")
			} else {
				writeColorized("已复制到剪贴板，可直接 Ctrl+V 粘贴。\n")
			}
		case 'o':
			if files.html == "" {
				writeColorized("没有生成 HTML 报告。\n")
				continue
			}
			if err := openPath(files.html); err != nil {
				writeColorized("打开失败：" + errText(err) + "\n")
			}
		case 'i':
			if err := openPath(files.dir); err != nil {
				writeColorized("打开失败：" + errText(err) + "\n")
			}
		}
	}
}

type reportFiles struct {
	dir  string
	html string
	csv  string
	json string
	txt  string
}

func writeReports(dir string, started time.Time, meta ReportMeta, source string, total, enabled int,
	opt Options, results []Result, local *LocalTLS, sugs []Suggestion, copyText string) reportFiles {

	out := reportFiles{dir: dir}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		fmt.Fprintln(os.Stderr, "警告：无法创建输出目录 "+dir+"："+err.Error())
		return out
	}
	prefix := filepath.Join(dir, "netcheck-"+started.Format("20060102-150405"))

	if data, err := buildHTML(meta, source, total, enabled, opt, results, local, sugs, copyText); err == nil {
		out.html = prefix + ".html"
		if err := os.WriteFile(out.html, data, 0o644); err != nil {
			fmt.Fprintln(os.Stderr, "警告：写 HTML 报告失败："+err.Error())
			out.html = ""
		}
	} else {
		fmt.Fprintln(os.Stderr, "警告：生成 HTML 报告失败："+err.Error())
	}

	if data, err := buildCSV(results); err == nil {
		out.csv = prefix + ".csv"
		if err := os.WriteFile(out.csv, data, 0o644); err != nil {
			fmt.Fprintln(os.Stderr, "警告：写 CSV 失败："+err.Error())
			out.csv = ""
		}
	} else {
		fmt.Fprintln(os.Stderr, "警告：生成 CSV 失败："+err.Error())
	}

	if data, err := buildJSON(meta, source, total, enabled, results, local, sugs); err == nil {
		out.json = prefix + ".json"
		if err := os.WriteFile(out.json, data, 0o644); err != nil {
			fmt.Fprintln(os.Stderr, "警告：写 JSON 失败："+err.Error())
			out.json = ""
		}
	} else {
		fmt.Fprintln(os.Stderr, "警告：生成 JSON 失败："+err.Error())
	}

	out.txt = prefix + ".txt"
	// 带 BOM：Win7 记事本双击打开才能正确识别 UTF-8。
	if err := os.WriteFile(out.txt, []byte("\ufeff"+toCRLF(copyText)), 0o644); err != nil {
		fmt.Fprintln(os.Stderr, "警告：写文本报告失败："+err.Error())
		out.txt = ""
	}
	return out
}

func printReportPaths(files reportFiles, copied bool) {
	var lines []string
	for _, p := range []string{files.html, files.csv, files.json, files.txt} {
		if p != "" {
			lines = append(lines, "  "+p)
		}
	}
	if len(lines) > 0 {
		writeColorized("\n报告文件：\n")
		for _, l := range lines {
			writeColorized(l + "\n")
		}
	}
	if copied {
		writeColorized("已复制到剪贴板（可直接粘贴到工单 / 群聊）。\n")
	} else {
		writeColorized("未自动复制（可在报告里复制，或按 C 复制）。\n")
	}
}

// resolveTargetsPath 依次尝试：显式参数 → 当前目录 targets.csv → exe 同级 targets.csv。
func resolveTargetsPath(flagVal string, explicit bool) string {
	if explicit {
		return flagVal
	}
	if fileExists("targets.csv") {
		return "targets.csv"
	}
	if exe, err := os.Executable(); err == nil {
		p := filepath.Join(filepath.Dir(exe), "targets.csv")
		if fileExists(p) {
			return p
		}
	}
	return "targets.csv"
}

// defaultOutDir 优先写在 exe 同级目录（U 盘 / 桌面直接可拿），不可写时退回当前目录。
func defaultOutDir() string {
	exe, err := os.Executable()
	if err != nil {
		return "."
	}
	dir := filepath.Dir(exe)
	probe := filepath.Join(dir, ".netcheck-write-test")
	if err := os.WriteFile(probe, []byte("ok"), 0o644); err != nil {
		return "."
	}
	_ = os.Remove(probe)
	return dir
}

func enabledTargets(targets []Target) []Target {
	var out []Target
	for _, t := range targets {
		if t.Enabled {
			out = append(out, t)
		}
	}
	return out
}

// shouldOpenInBrowser 只打开 4 个应用后台页面（/adm/），文件服务器与 VIP 不需要人工确认。
func shouldOpenInBrowser(t Target) bool {
	return t.Scheme == "https" && strings.Contains(strings.ToLower(t.Path), "adm")
}

func pickProbeURL(targets []Target, override string) string {
	if override != "" {
		return override
	}
	for _, t := range targets {
		if t.Scheme == "https" {
			return targetURL(t)
		}
	}
	return ""
}

// detectEgressIP 用 UDP「连接」让系统选路，不实际发包，拿到本次巡检的源地址。
func detectEgressIP(targets []Target) string {
	for _, t := range targets {
		conn, err := net.DialTimeout("udp4", net.JoinHostPort(t.Host, strconv.Itoa(t.Port)), 800*time.Millisecond)
		if err != nil {
			continue
		}
		addr, ok := conn.LocalAddr().(*net.UDPAddr)
		conn.Close()
		if ok && addr.IP != nil && !addr.IP.IsUnspecified() {
			return addr.IP.String()
		}
	}
	return "-"
}
