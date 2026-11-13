//go:build !windows

package main

import (
	"bufio"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"runtime"
	"strings"
)

var stdinReader = bufio.NewReader(os.Stdin)

// ANSI 着色只在交互终端里启用：重定向 / 管道 / NO_COLOR / TERM=dumb 一律输出纯文本，
// 避免日志里混进转义序列。
var ansiEnabled = detectANSI()

func detectANSI() bool {
	if os.Getenv("NO_COLOR") != "" || strings.EqualFold(os.Getenv("TERM"), "dumb") {
		return false
	}
	info, err := os.Stdout.Stat()
	if err != nil {
		return false
	}
	return info.Mode()&os.ModeCharDevice != 0
}

func consoleWrite(s string) {
	fmt.Print(s)
}

func consoleColor(c color) {
	if !ansiEnabled {
		return
	}
	switch c {
	case colorHeader:
		fmt.Print("\x1b[96m")
	case colorPass:
		fmt.Print("\x1b[92m")
	case colorWarn:
		fmt.Print("\x1b[93m")
	case colorFail:
		fmt.Print("\x1b[91m")
	case colorDim:
		fmt.Print("\x1b[90m")
	default:
		fmt.Print("\x1b[0m")
	}
}

func consoleReset() {
	if ansiEnabled {
		fmt.Print("\x1b[0m")
	}
}

func interactiveConsole() bool {
	info, err := os.Stdin.Stat()
	if err != nil {
		return false
	}
	return info.Mode()&os.ModeCharDevice != 0
}

func waitKey() (rune, bool) {
	r, _, err := stdinReader.ReadRune()
	if err != nil {
		return 0, false
	}
	return r, true
}

func copyToClipboard(text string) error {
	var cmd *exec.Cmd
	if runtime.GOOS == "darwin" {
		cmd = exec.Command("pbcopy")
		// 精简环境（cron、无 LANG 的 shell）里 pbcopy 会把中文按空内容写入，
		// 强制 UTF-8 locale 只影响这个子进程，不改用户环境。
		cmd.Env = utf8Env()
	} else {
		cmd = exec.Command("xclip", "-selection", "clipboard")
	}
	cmd.Stdin = strings.NewReader(text)
	return cmd.Run()
}

func utf8Env() []string {
	env := os.Environ()
	lc := strings.ToUpper(os.Getenv("LC_ALL"))
	lang := strings.ToUpper(os.Getenv("LANG"))
	utf8 := strings.Contains(lc, "UTF-8") || strings.Contains(lc, "UTF8") ||
		strings.Contains(lang, "UTF-8") || strings.Contains(lang, "UTF8")
	if utf8 {
		return env
	}
	return append(env, "LC_ALL=en_US.UTF-8", "LANG=en_US.UTF-8")
}

func openPath(path string) error {
	var cmd *exec.Cmd
	if runtime.GOOS == "darwin" {
		cmd = exec.Command("open", path)
	} else {
		cmd = exec.Command("xdg-open", path)
	}
	cmd.Stdout = io.Discard
	cmd.Stderr = io.Discard
	return cmd.Start()
}

func openURL(url string) error {
	if !strings.Contains(url, "://") {
		return errors.New("不是 URL")
	}
	return openPath(url)
}

// openURLWithBrowser 在 macOS 上明确用 Safari 打开（与 Win7 用 IE 对应，代表系统自带浏览器）；
// 不是 macOS 或 Safari 启动失败时回退默认浏览器。
func openURLWithBrowser(url string) error {
	if !strings.Contains(url, "://") {
		return errors.New("不是 URL")
	}
	if runtime.GOOS == "darwin" {
		cmd := exec.Command("open", "-a", "Safari", url)
		cmd.Stdout = io.Discard
		cmd.Stderr = io.Discard
		if err := cmd.Start(); err == nil {
			return nil
		}
	}
	return openURL(url)
}

// macOS / Linux 的终端是行缓冲，读一个 rune 需要回车；提示里写清楚，避免按了没反应。
func exitPrompt() string {
	return "\n按回车退出…"
}

func interactPrompt() string {
	return "\n输入 C 复制 / O 打开报告 / I 打开文件夹 / Q 退出，回车确认 > "
}
