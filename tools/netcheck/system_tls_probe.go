package main

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"runtime"
	"strings"
	"time"
)

// probeOutcome 是系统栈实测结果。state: off / ok / fail / skipped。
type probeOutcome struct {
	State  string
	Detail string
}

// systemTLSBackend 返回当前平台的系统 TLS 栈名称，以及 curl -V 输出里应出现的后端标识。
// 空标识表示该平台不支持系统栈实测。
func systemTLSBackend() (name, token string) {
	switch runtime.GOOS {
	case "windows":
		return "Schannel", "Schannel"
	case "darwin":
		return "SecureTransport", "SecureTransport"
	}
	return "", ""
}

// probeSystemTLS12 借 curl 的系统栈后端实测能否协商 TLS 1.2。
// Go 的 TLS 栈不经过系统栈（Windows=Schannel / macOS=SecureTransport），
// 所以「Go 能连」不等于「浏览器能连」——这一步专门补这个缺口。
// 只在显式 --system-tls-probe 时执行，且只发一个只读 GET。
func probeSystemTLS12(targetURL string, timeout time.Duration) probeOutcome {
	name, token := systemTLSBackend()
	if token == "" {
		return probeOutcome{State: "skipped", Detail: "当前平台不做系统栈实测（仅 Windows / macOS 支持）"}
	}

	path, err := exec.LookPath("curl.exe")
	if err != nil {
		path, err = exec.LookPath("curl")
	}
	if err != nil {
		return probeOutcome{State: "skipped", Detail: "本机未找到 curl，跳过实测（其余结论仍有效）"}
	}

	verOut, err := exec.Command(path, "-V").Output()
	if err != nil {
		return probeOutcome{State: "skipped", Detail: "无法读取 curl 版本，跳过实测"}
	}
	if !strings.Contains(string(verOut), token) {
		return probeOutcome{
			State:  "skipped",
			Detail: fmt.Sprintf("本机 curl 不是 %s 后端，无法代表系统栈", name),
		}
	}
	if targetURL == "" {
		return probeOutcome{State: "skipped", Detail: "没有可用的 https 目标，跳过实测"}
	}

	base := []string{"-sS", "-k", "-o", os.DevNull, "--max-time",
		fmt.Sprintf("%d", maxInt(1, int(timeout.Seconds()))), "--tlsv1.2", "-w", "%{http_code}"}

	start := time.Now()
	stdout, stderr, code, unknownMax := runCurl(path, append(append([]string{}, base...), "--tls-max", "1.2", targetURL))
	if unknownMax {
		// 老版本 curl 不认 --tls-max：退化为「TLS 1.2 或更高」，结论里注明。
		stdout, stderr, code, _ = runCurl(path, append(append([]string{}, base...), targetURL))
	}
	elapsed := durationText(time.Since(start))

	if code != 0 {
		detail := fmt.Sprintf("%s 无法协商 TLS 1.2（curl 退出码 %d）：%s", name, code, firstLine(stderr))
		if unknownMax {
			detail += "；本机 curl 不支持 --tls-max，未强制上限"
		}
		return probeOutcome{State: "fail", Detail: detail}
	}
	return probeOutcome{
		State:  "ok",
		Detail: fmt.Sprintf("%s 成功协商 TLS 1.2（HTTP %s，%s）", name, strings.TrimSpace(stdout), elapsed),
	}
}

func runCurl(path string, args []string) (stdout, stderr string, exitCode int, unknownOption bool) {
	cmd := exec.Command(path, args...)
	var outBuf, errBuf strings.Builder
	cmd.Stdout = &outBuf
	cmd.Stderr = &errBuf
	err := cmd.Run()
	stdout = outBuf.String()
	stderr = errBuf.String()
	if err == nil {
		return stdout, stderr, 0, false
	}
	var exitErr *exec.ExitError
	if errors.As(err, &exitErr) {
		code := exitErr.ExitCode()
		// 参数不认识时 curl 退出码为 2，stderr 明确写 option ... is unknown。
		if code == 2 && strings.Contains(strings.ToLower(stderr), "unknown") {
			return stdout, stderr, code, true
		}
		return stdout, stderr, code, false
	}
	return stdout, err.Error(), -1, false
}

func firstLine(s string) string {
	s = strings.TrimSpace(s)
	if s == "" {
		return "无错误输出"
	}
	if i := strings.IndexAny(s, "\r\n"); i >= 0 {
		s = s[:i]
	}
	rs := []rune(s)
	if len(rs) > 160 {
		return string(rs[:160]) + "…"
	}
	return s
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}
