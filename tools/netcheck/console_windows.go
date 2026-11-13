//go:build windows

package main

import (
	"fmt"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"unsafe"
)

var (
	kernel32 = syscall.NewLazyDLL("kernel32.dll")
	user32   = syscall.NewLazyDLL("user32.dll")
	shell32  = syscall.NewLazyDLL("shell32.dll")

	procGetStdHandle                  = kernel32.NewProc("GetStdHandle")
	procWriteConsoleW                 = kernel32.NewProc("WriteConsoleW")
	procGetConsoleMode                = kernel32.NewProc("GetConsoleMode")
	procSetConsoleTextAttribute       = kernel32.NewProc("SetConsoleTextAttribute")
	procGetNumberOfConsoleInputEvents = kernel32.NewProc("GetNumberOfConsoleInputEvents")
	procReadConsoleInputW             = kernel32.NewProc("ReadConsoleInputW")
	procWaitForSingleObject           = kernel32.NewProc("WaitForSingleObject")
	procGlobalAlloc                   = kernel32.NewProc("GlobalAlloc")
	procGlobalLock                    = kernel32.NewProc("GlobalLock")
	procGlobalUnlock                  = kernel32.NewProc("GlobalUnlock")
	procGlobalFree                    = kernel32.NewProc("GlobalFree")

	procOpenClipboard    = user32.NewProc("OpenClipboard")
	procEmptyClipboard   = user32.NewProc("EmptyClipboard")
	procSetClipboardData = user32.NewProc("SetClipboardData")
	procCloseClipboard   = user32.NewProc("CloseClipboard")

	procShellExecuteW = shell32.NewProc("ShellExecuteW")
)

const (
	stdInputHandle  = 0xFFFFFFF0 // -10
	stdOutputHandle = 0xFFFFFFF5 // -11

	gmemMoveable  = 0x0002
	cfUnicodeText = 13

	waitInfinite = 0xFFFFFFFF
)

func stdoutHandle() uintptr {
	h, _, _ := procGetStdHandle.Call(uintptr(stdOutputHandle))
	return h
}

// u2p 把 GlobalLock 返回的地址还原成指针。Win32 只能给 uintptr，
// 这里不做指针算术、生命周期由 HGLOBAL 保证；vet 的 unsafeptr 检查会误报，故单独封装。
func u2p(p uintptr) unsafe.Pointer {
	return *(*unsafe.Pointer)(unsafe.Pointer(&p))
}

// consoleWrite 用 WriteConsoleW 直接写 UTF-16，绕开 Win7 控制台代码页（GBK）的乱码问题；
// 输出被重定向到文件时 WriteConsoleW 不可用，退回 UTF-8 字节。
func consoleWrite(s string) {
	h := stdoutHandle()
	var mode uint32
	if r, _, _ := procGetConsoleMode.Call(h, uintptr(unsafe.Pointer(&mode))); r == 0 {
		_, _ = os.Stdout.WriteString(s)
		return
	}
	s = strings.ReplaceAll(s, "\r\n", "\n")
	s = strings.ReplaceAll(s, "\n", "\r\n")
	utf16, err := syscall.UTF16FromString(s)
	if err != nil || len(utf16) <= 1 {
		return
	}
	var written uint32
	procWriteConsoleW.Call(h, uintptr(unsafe.Pointer(&utf16[0])), uintptr(len(utf16)-1),
		uintptr(unsafe.Pointer(&written)), 0)
}

func consoleColor(c color) {
	attr := uint16(7)
	switch c {
	case colorHeader:
		attr = 11 // 亮青
	case colorPass:
		attr = 10 // 亮绿
	case colorWarn:
		attr = 14 // 亮黄
	case colorFail:
		attr = 12 // 亮红
	case colorDim:
		attr = 8 // 灰
	}
	procSetConsoleTextAttribute.Call(stdoutHandle(), uintptr(attr))
}

func consoleReset() {
	consoleColor(colorDefault)
}

func interactiveConsole() bool {
	var mode uint32
	if r, _, _ := procGetConsoleMode.Call(stdoutHandle(), uintptr(unsafe.Pointer(&mode))); r == 0 {
		return false
	}
	h, _, _ := procGetStdHandle.Call(uintptr(stdInputHandle))
	var inMode uint32
	r, _, _ := procGetConsoleMode.Call(h, uintptr(unsafe.Pointer(&inMode)))
	return r != 0
}

type keyEventRecord struct {
	KeyDown         int32
	RepeatCount     uint16
	VirtualKeyCode  uint16
	VirtualScanCode uint16
	UnicodeChar     uint16
	ControlKeyState uint32
}

type inputRecord struct {
	EventType uint16
	_         uint16
	Key       keyEventRecord
}

const keyEventType = 1

// waitKey 阻塞等待单个按键（不需要回车），返回对应的字符。
func waitKey() (rune, bool) {
	h, _, _ := procGetStdHandle.Call(uintptr(stdInputHandle))
	for {
		var events uint32
		if r, _, _ := procGetNumberOfConsoleInputEvents.Call(h, uintptr(unsafe.Pointer(&events))); r == 0 || events == 0 {
			procWaitForSingleObject.Call(h, waitInfinite)
		}
		var rec inputRecord
		var n uint32
		r, _, _ := procReadConsoleInputW.Call(h, uintptr(unsafe.Pointer(&rec)), 1, uintptr(unsafe.Pointer(&n)))
		if r == 0 || n == 0 {
			return 0, false
		}
		if rec.EventType != keyEventType || rec.Key.KeyDown == 0 || rec.Key.UnicodeChar == 0 {
			continue
		}
		return rune(rec.Key.UnicodeChar), true
	}
}

// copyToClipboard 写 CF_UNICODETEXT（\r\n 换行），Win7 的记事本 / 工单系统都能直接粘贴。
func copyToClipboard(text string) error {
	text = strings.ReplaceAll(text, "\r\n", "\n")
	text = strings.ReplaceAll(text, "\r", "\n")
	text = strings.ReplaceAll(text, "\n", "\r\n")
	utf16, err := syscall.UTF16FromString(text)
	if err != nil {
		return err
	}
	size := len(utf16) * 2
	h, _, _ := procGlobalAlloc.Call(gmemMoveable, uintptr(size))
	if h == 0 {
		return clipboardFallback(text)
	}
	ptr, _, _ := procGlobalLock.Call(h)
	if ptr == 0 {
		procGlobalFree.Call(h)
		return clipboardFallback(text)
	}
	dst := unsafe.Slice((*uint16)(u2p(ptr)), len(utf16))
	copy(dst, utf16)
	procGlobalUnlock.Call(h)

	if r, _, _ := procOpenClipboard.Call(0); r == 0 {
		procGlobalFree.Call(h)
		return clipboardFallback(text)
	}
	defer procCloseClipboard.Call()
	procEmptyClipboard.Call()
	if r, _, _ := procSetClipboardData.Call(cfUnicodeText, h); r == 0 {
		procGlobalFree.Call(h)
		return clipboardFallback(text)
	}
	// SetClipboardData 成功后内存归系统所有，不能再释放。
	return nil
}

// clipboardFallback 在 API 失败时借 PowerShell 2.0 的 Get-Content -Encoding Unicode 兜底。
func clipboardFallback(text string) error {
	f, err := os.CreateTemp("", "netcheck-clip-*.txt")
	if err != nil {
		return err
	}
	path := f.Name()
	defer os.Remove(path)

	utf16, err := syscall.UTF16FromString(text)
	if err != nil {
		f.Close()
		return err
	}
	buf := make([]byte, 2+len(utf16)*2)
	buf[0], buf[1] = 0xFF, 0xFE
	for i, v := range utf16 {
		buf[2+i*2] = byte(v)
		buf[3+i*2] = byte(v >> 8)
	}
	if _, err := f.Write(buf); err != nil {
		f.Close()
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	script := fmt.Sprintf("Get-Content -LiteralPath '%s' -Encoding Unicode -Raw | clip", path)
	return exec.Command("powershell", "-NoProfile", "-NonInteractive", "-Command", script).Run()
}

func shellOpen(file, params string) error {
	op, _ := syscall.UTF16PtrFromString("open")
	filePtr, err := syscall.UTF16PtrFromString(file)
	if err != nil {
		return err
	}
	var paramsPtr *uint16
	if params != "" {
		paramsPtr, err = syscall.UTF16PtrFromString(params)
		if err != nil {
			return err
		}
	}
	r, _, callErr := procShellExecuteW.Call(0,
		uintptr(unsafe.Pointer(op)),
		uintptr(unsafe.Pointer(filePtr)),
		uintptr(unsafe.Pointer(paramsPtr)),
		0, 1 /* SW_SHOWNORMAL */)
	if r <= 32 {
		if callErr != nil {
			return callErr
		}
		return fmt.Errorf("ShellExecute 失败（返回 %d）", r)
	}
	return nil
}

func openPath(path string) error {
	return shellOpen(path, "")
}

func openURL(url string) error {
	return shellOpen(url, "")
}

// openURLWithBrowser 用 IE 打开，方便现场按 IE11 的真实能力人工确认页面。
func openURLWithBrowser(url string) error {
	if err := shellOpen("iexplore.exe", url); err != nil {
		return openURL(url)
	}
	return nil
}

// exitPrompt / interactPrompt 在 Windows 上单键即生效。
func exitPrompt() string {
	return "\n按任意键退出…"
}

func interactPrompt() string {
	return "\n按 C 复制结果  O 打开报告  I 打开文件夹  Q 退出 > "
}
