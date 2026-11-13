package main

import (
	"encoding/csv"
	"fmt"
	"net"
	"os"
	"strconv"
	"strings"
)

// builtinTargets 是编译进 exe 的默认清单，与 targets.sample.csv 保持一致。
// 按原始巡检清单去重后共 12 条：4 个应用入口、2 个后端 VIP、6 个文件服务器地址。
func builtinTargets() []Target {
	return []Target{
		{Name: "posstore-offline", Group: "应用", Host: "posstore-offline.cdf-hn.com", Port: 443, Scheme: "https", Path: "/adm/", Expect: "2xx", Enabled: true},
		{Name: "possvc-offline", Group: "应用", Host: "possvc-offline.cdf-hn.com", Port: 443, Scheme: "https", Path: "/adm/", Expect: "2xx", Enabled: true},
		{Name: "posstore", Group: "应用", Host: "posstore.cdf-hn.com", Port: 443, Scheme: "https", Path: "/pos/adm/", Expect: "2xx", Enabled: true},
		{Name: "possvc", Group: "应用", Host: "possvc.cdf-hn.com", Port: 443, Scheme: "https", Path: "/pos/adm/", Expect: "2xx", Enabled: true},
		{Name: "backend-110", Group: "后端", Host: "10.178.8.110", Port: 443, Scheme: "tls", Enabled: true},
		{Name: "backend-24", Group: "后端", Host: "10.196.104.24", Port: 443, Scheme: "tls", Enabled: true},
		{Name: "update-cos", Group: "文件", Host: "pos-update-txyprod-cos.cdf-hn.com", Port: 443, Scheme: "https", Path: "/", Expect: "any", Enabled: true},
		{Name: "file-124", Group: "文件", Host: "10.178.8.124", Port: 80, Scheme: "http", Path: "/", Expect: "any", Enabled: true},
		{Name: "file-141", Group: "文件", Host: "10.178.8.141", Port: 80, Scheme: "http", Path: "/", Expect: "any", Enabled: true},
		{Name: "file-142", Group: "文件", Host: "10.178.8.142", Port: 80, Scheme: "http", Path: "/", Expect: "any", Enabled: true},
		{Name: "file-47", Group: "文件", Host: "10.181.8.47", Port: 80, Scheme: "http", Path: "/", Expect: "any", Enabled: true},
		{Name: "file-48", Group: "文件", Host: "10.181.8.48", Port: 80, Scheme: "http", Path: "/", Expect: "any", Enabled: true},
	}
}

// targetURL 只在展示与 HTTP 请求时使用；默认端口不带 :443/:80。
func targetURL(t Target) string {
	host := t.Host
	needPort := (t.Scheme == "https" && t.Port != 443) || (t.Scheme == "http" && t.Port != 80)
	if needPort {
		host = net.JoinHostPort(t.Host, strconv.Itoa(t.Port))
	} else if ip := net.ParseIP(t.Host); ip != nil && ip.To4() == nil {
		host = "[" + t.Host + "]"
	}
	path := t.Path
	if path == "" {
		path = "/"
	}
	if !strings.HasPrefix(path, "/") {
		path = "/" + path
	}
	return t.Scheme + "://" + host + path
}

func fileExists(path string) bool {
	info, err := os.Stat(path)
	return err == nil && !info.IsDir()
}

// loadTargets 读取 CSV；explicit=false 且文件不存在时回退内置清单，explicit=true 时缺失即报错。
// CSV 存在时是全量替换，不做按行合并——行为最容易预期。
func loadTargets(path string, explicit bool) ([]Target, string, error) {
	if path == "" || (!explicit && !fileExists(path)) {
		return builtinTargets(), "内置清单", nil
	}
	f, err := os.Open(path)
	if err != nil {
		if !explicit && os.IsNotExist(err) {
			return builtinTargets(), "内置清单", nil
		}
		return nil, "", fmt.Errorf("打开目标清单 %s 失败：%w", path, err)
	}
	defer f.Close()

	r := csv.NewReader(f)
	r.TrimLeadingSpace = true
	r.FieldsPerRecord = -1
	rows, err := r.ReadAll()
	if err != nil {
		return nil, "", fmt.Errorf("解析 %s 失败：%w", path, err)
	}
	if len(rows) < 2 {
		return nil, "", fmt.Errorf("%s 至少需要表头和一行目标", path)
	}

	head := map[string]int{}
	for i, h := range rows[0] {
		h = strings.TrimSpace(strings.TrimPrefix(h, "\ufeff"))
		head[strings.ToLower(h)] = i
	}
	for _, col := range []string{"name", "host", "port", "scheme"} {
		if _, ok := head[col]; !ok {
			return nil, "", fmt.Errorf("%s 缺少必需列 %q", path, col)
		}
	}

	get := func(row []string, col string) string {
		idx, ok := head[col]
		if !ok || idx >= len(row) {
			return ""
		}
		return strings.TrimSpace(row[idx])
	}

	var targets []Target
	seen := map[string]bool{}
	for n, row := range rows[1:] {
		if len(strings.TrimSpace(strings.Join(row, ""))) == 0 {
			continue
		}
		port, err := strconv.Atoi(get(row, "port"))
		if err != nil {
			return nil, "", fmt.Errorf("%s 第 %d 行端口不是数字：%q", path, n+2, get(row, "port"))
		}
		t := Target{
			Name:       get(row, "name"),
			Group:      get(row, "group"),
			Host:       get(row, "host"),
			Port:       port,
			Scheme:     get(row, "scheme"),
			Path:       get(row, "path"),
			Expect:     get(row, "expect"),
			SNI:        get(row, "sni"),
			HostHeader: get(row, "host_header"),
			Enabled:    parseEnabled(get(row, "enabled")),
		}
		if err := normalizeTarget(&t); err != nil {
			return nil, "", fmt.Errorf("%s 第 %d 行：%w", path, n+2, err)
		}
		if seen[t.Name] {
			return nil, "", fmt.Errorf("%s 第 %d 行：名称 %q 重复", path, n+2, t.Name)
		}
		seen[t.Name] = true
		targets = append(targets, t)
	}
	if len(targets) == 0 {
		return nil, "", fmt.Errorf("%s 没有有效目标", path)
	}
	enabled := 0
	for _, t := range targets {
		if t.Enabled {
			enabled++
		}
	}
	if enabled == 0 {
		return nil, "", fmt.Errorf("%s 里没有启用的目标（enabled 全为 0）", path)
	}
	return targets, path, nil
}

func parseEnabled(s string) bool {
	switch strings.ToLower(strings.TrimSpace(s)) {
	case "", "1", "true", "yes", "on", "y":
		return true
	default:
		return false
	}
}

func normalizeTarget(t *Target) error {
	t.Scheme = strings.ToLower(strings.TrimSpace(t.Scheme))
	switch t.Scheme {
	case "https", "http", "tls":
	default:
		return fmt.Errorf("scheme 只能是 https/http/tls，当前为 %q", t.Scheme)
	}
	t.Name = strings.TrimSpace(t.Name)
	if t.Name == "" {
		return fmt.Errorf("name 不能为空")
	}
	t.Host = strings.TrimSpace(t.Host)
	if t.Host == "" {
		return fmt.Errorf("host 不能为空")
	}
	if strings.Contains(t.Host, "://") || strings.ContainsAny(t.Host, "/ \t") {
		return fmt.Errorf("host 只填域名或 IP，不要带 scheme/路径：%q", t.Host)
	}
	if t.Port < 1 || t.Port > 65535 {
		return fmt.Errorf("port 超出 1-65535：%d", t.Port)
	}
	if t.Group == "" {
		t.Group = "未分组"
	}
	t.SNI = strings.TrimSpace(t.SNI)
	t.HostHeader = strings.TrimSpace(t.HostHeader)

	if t.Scheme == "tls" {
		t.Path = ""
		t.Expect = ""
		return nil
	}

	if t.Path == "" {
		t.Path = "/"
	}
	if !strings.HasPrefix(t.Path, "/") {
		t.Path = "/" + t.Path
	}
	t.Expect = strings.ToLower(strings.TrimSpace(t.Expect))
	switch t.Expect {
	case "":
		if t.Scheme == "https" {
			t.Expect = "2xx"
		} else {
			t.Expect = "any"
		}
	case "any", "2xx", "3xx", "strict":
	default:
		if !isNumericExpect(t.Expect) {
			return fmt.Errorf("expect 只能是 any/2xx/3xx/strict 或 100-599 的状态码，当前为 %q", t.Expect)
		}
	}
	return nil
}

func isNumericExpect(s string) bool {
	if len(s) != 3 {
		return false
	}
	n, err := strconv.Atoi(s)
	return err == nil && n >= 100 && n <= 599
}
