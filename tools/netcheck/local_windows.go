//go:build windows

package main

import (
	"os"
	"runtime"
	"strings"
	"syscall"
	"unsafe"
)

var (
	advapi32             = syscall.NewLazyDLL("advapi32.dll")
	procRegOpenKeyExW    = advapi32.NewProc("RegOpenKeyExW")
	procRegQueryValueExW = advapi32.NewProc("RegQueryValueExW")
	procRegCloseKey      = advapi32.NewProc("RegCloseKey")
)

const (
	hkeyCurrentUser   = 0x80000001
	hkeyLocalMachine  = 0x80000002
	keyRead           = 0x20019
	regDWORD          = 4
	regSZ             = 1
	regExpandSZ       = 2
	errorFileNotFound = 2
	errorPathNotFound = 3
)

func regOpen(root uintptr, subkey string) (syscall.Handle, error) {
	path, err := syscall.UTF16PtrFromString(subkey)
	if err != nil {
		return 0, err
	}
	var h syscall.Handle
	r, _, _ := procRegOpenKeyExW.Call(root, uintptr(unsafe.Pointer(path)), 0, keyRead, uintptr(unsafe.Pointer(&h)))
	if r != 0 {
		return 0, syscall.Errno(r)
	}
	return h, nil
}

func regReadDWORD(root uintptr, subkey, name string) (uint32, bool, error) {
	h, err := regOpen(root, subkey)
	if err != nil {
		if isRegMissing(err) {
			return 0, false, nil
		}
		return 0, false, err
	}
	defer procRegCloseKey.Call(uintptr(h))

	namePtr, err := syscall.UTF16PtrFromString(name)
	if err != nil {
		return 0, false, err
	}
	var typ, size uint32
	r, _, _ := procRegQueryValueExW.Call(uintptr(h), uintptr(unsafe.Pointer(namePtr)), 0,
		uintptr(unsafe.Pointer(&typ)), 0, uintptr(unsafe.Pointer(&size)))
	if r != 0 || typ != regDWORD || size != 4 {
		return 0, false, nil
	}
	var val uint32
	size = 4
	r, _, _ = procRegQueryValueExW.Call(uintptr(h), uintptr(unsafe.Pointer(namePtr)), 0,
		uintptr(unsafe.Pointer(&typ)), uintptr(unsafe.Pointer(&val)), uintptr(unsafe.Pointer(&size)))
	if r != 0 {
		return 0, false, nil
	}
	return val, true, nil
}

func regReadString(root uintptr, subkey, name string) string {
	h, err := regOpen(root, subkey)
	if err != nil {
		return ""
	}
	defer procRegCloseKey.Call(uintptr(h))

	namePtr, err := syscall.UTF16PtrFromString(name)
	if err != nil {
		return ""
	}
	var typ, size uint32
	r, _, _ := procRegQueryValueExW.Call(uintptr(h), uintptr(unsafe.Pointer(namePtr)), 0,
		uintptr(unsafe.Pointer(&typ)), 0, uintptr(unsafe.Pointer(&size)))
	if r != 0 || (typ != regSZ && typ != regExpandSZ) || size < 2 || size > 64*1024 {
		return ""
	}
	buf := make([]uint16, size/2+1)
	r, _, _ = procRegQueryValueExW.Call(uintptr(h), uintptr(unsafe.Pointer(namePtr)), 0,
		uintptr(unsafe.Pointer(&typ)), uintptr(unsafe.Pointer(&buf[0])), uintptr(unsafe.Pointer(&size)))
	if r != 0 {
		return ""
	}
	return syscall.UTF16ToString(buf)
}

func isRegMissing(err error) bool {
	code := uint32(0)
	if e, ok := err.(syscall.Errno); ok {
		code = uint32(e)
	}
	return code == errorFileNotFound || code == errorPathNotFound
}

func platformLocalSignals() localSignals {
	s := localSignals{
		OSName:        regReadString(hkeyLocalMachine, `SOFTWARE\Microsoft\Windows NT\CurrentVersion`, "ProductName"),
		Arch:          archText(),
		Platform:      "windows",
		SchannelTLS12: "absent",
	}
	if s.OSName == "" {
		s.OSName = "Windows"
	}
	ver := regReadString(hkeyLocalMachine, `SOFTWARE\Microsoft\Windows NT\CurrentVersion`, "CurrentVersion")
	build := regReadString(hkeyLocalMachine, `SOFTWARE\Microsoft\Windows NT\CurrentVersion`, "CurrentBuild")
	sp := regReadString(hkeyLocalMachine, `SOFTWARE\Microsoft\Windows NT\CurrentVersion`, "CSDVersion")
	s.OSVersion = strings.TrimSpace(strings.Join(nonEmpty(ver+"."+build, sp), " "))

	var regErrs []string

	// IE「使用 TLS 1.2」勾选项。
	val, ok, err := regReadDWORD(hkeyCurrentUser,
		`Software\Microsoft\Windows\CurrentVersion\Internet Settings`, "SecureProtocols")
	if err != nil {
		regErrs = append(regErrs, "HKCU SecureProtocols："+err.Error())
	}
	s.SecureProtocols, s.SecureProtocolsOK = val, ok

	// WinHTTP（KB3140245 引入）默认安全协议。
	// 64 位 exe 默认读 64 位视图；部分管理员只改了 32 位视图，这里再兜一次。
	val, ok, err = regReadDWORD(hkeyLocalMachine,
		`SOFTWARE\Microsoft\Windows\CurrentVersion\Internet Settings\WinHttp`, "DefaultSecureProtocols")
	if err == nil && !ok {
		val, ok, err = regReadDWORD(hkeyLocalMachine,
			`SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Internet Settings\WinHttp`, "DefaultSecureProtocols")
	}
	if err != nil {
		regErrs = append(regErrs, "WinHTTP DefaultSecureProtocols："+err.Error())
	}
	s.WinHTTPDefault, s.WinHTTPDefaultOK = val, ok

	// Schannel TLS 1.2 客户端协议开关。
	const schannelKey = `SYSTEM\CurrentControlSet\Control\SecurityProviders\SCHANNEL\Protocols\TLS 1.2\Client`
	enabled, hasEnabled, err := regReadDWORD(hkeyLocalMachine, schannelKey, "Enabled")
	if err != nil {
		regErrs = append(regErrs, "Schannel TLS 1.2："+err.Error())
	}
	disabledByDefault, hasDBD, err := regReadDWORD(hkeyLocalMachine, schannelKey, "DisabledByDefault")
	if err != nil {
		regErrs = append(regErrs, "Schannel TLS 1.2："+err.Error())
	}
	switch {
	case hasEnabled && enabled == 0:
		s.SchannelTLS12 = "disabled"
	case hasEnabled:
		s.SchannelTLS12 = "enabled"
	case hasDBD && disabledByDefault != 0:
		s.SchannelTLS12 = "disabledByDefault"
	}

	s.RegistryErr = strings.Join(regErrs, "；")
	return s
}

func archText() string {
	arch := os.Getenv("PROCESSOR_ARCHITECTURE")
	if w := os.Getenv("PROCESSOR_ARCHITEW6432"); w != "" {
		arch = w
	}
	if arch == "" {
		arch = runtime.GOARCH
	}
	return arch
}

func nonEmpty(in ...string) []string {
	var out []string
	for _, s := range in {
		if strings.TrimSpace(s) != "" {
			out = append(out, strings.TrimSpace(s))
		}
	}
	return out
}
