package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestBuiltinTargetsShape(t *testing.T) {
	targets := builtinTargets()
	if len(targets) != 12 {
		t.Fatalf("内置目标应为 12 条（去重后），实际 %d 条", len(targets))
	}
	groups := map[string]int{}
	names := map[string]bool{}
	for _, tg := range targets {
		cp := tg
		if err := normalizeTarget(&cp); err != nil {
			t.Errorf("%s 不合法：%v", cp.Name, err)
		}
		if names[cp.Name] {
			t.Errorf("名称重复：%s", cp.Name)
		}
		names[cp.Name] = true
		groups[cp.Group]++
		if !cp.Enabled {
			t.Errorf("%s 默认应启用", cp.Name)
		}
		if cp.Scheme == "tls" && (cp.Path != "" || cp.Expect != "") {
			t.Errorf("tls 目标不应带 path/expect：%+v", cp)
		}
	}
	want := map[string]int{"应用": 4, "后端": 2, "文件": 6}
	for g, n := range want {
		if groups[g] != n {
			t.Errorf("分组 %s 应为 %d 条，实际 %d 条", g, n, groups[g])
		}
	}
}

func writeTempFile(t *testing.T, name, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), name)
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatalf("写临时文件失败：%v", err)
	}
	return path
}

func TestLoadTargetsCSVReplacesBuiltin(t *testing.T) {
	path := writeTempFile(t, "targets.csv",
		"\ufeffname,group,host,port,scheme,path,expect,sni,host_header,enabled\r\n"+
			"app-a,应用,pos.example.com,443,https,,,,\r\n"+
			"file-b,文件,10.0.0.9,80,http,/pkg,any,,,0\r\n")

	targets, source, err := loadTargets(path, true)
	if err != nil {
		t.Fatalf("加载失败：%v", err)
	}
	if source != path {
		t.Errorf("source 应为 %s，实际 %s", path, source)
	}
	if len(targets) != 2 {
		t.Fatalf("应为全量替换（2 条），实际 %d 条", len(targets))
	}
	a := targets[0]
	if a.Path != "/" || a.Expect != "2xx" || !a.Enabled {
		t.Errorf("https 默认值不对：%+v", a)
	}
	b := targets[1]
	if b.Expect != "any" || b.Enabled {
		t.Errorf("文件目标解析不对：%+v", b)
	}
}

func TestSampleCSVParses(t *testing.T) {
	targets, _, err := loadTargets("targets.sample.csv", true)
	if err != nil {
		t.Fatalf("targets.sample.csv 解析失败：%v", err)
	}
	if len(targets) != len(builtinTargets()) {
		t.Fatalf("样例清单应与内置清单条数一致：%d vs %d", len(targets), len(builtinTargets()))
	}
}

func TestLoadTargetsMissingFallsBackToBuiltin(t *testing.T) {
	targets, source, err := loadTargets(filepath.Join(t.TempDir(), "none.csv"), false)
	if err != nil {
		t.Fatalf("非显式缺失不应报错：%v", err)
	}
	if len(targets) != 12 || source != "内置清单" {
		t.Fatalf("应回退内置清单，实际 %d 条 / %s", len(targets), source)
	}
}

func TestLoadTargetsExplicitMissingIsError(t *testing.T) {
	if _, _, err := loadTargets(filepath.Join(t.TempDir(), "none.csv"), true); err == nil {
		t.Fatal("显式指定的清单缺失时必须报错")
	}
}

func TestLoadTargetsRejectsBadInput(t *testing.T) {
	cases := []struct {
		name    string
		content string
		want    string
	}{
		{
			name:    "缺少 host 列",
			content: "name,port,scheme\napp,443,https\n",
			want:    `缺少必需列 "host"`,
		},
		{
			name:    "端口不是数字",
			content: "name,host,port,scheme\napp,example.com,https,https\n",
			want:    "端口不是数字",
		},
		{
			name:    "scheme 非法",
			content: "name,host,port,scheme\napp,example.com,443,ftp\n",
			want:    "scheme",
		},
		{
			name:    "名称重复",
			content: "name,host,port,scheme\napp,example.com,443,https\napp,example.org,443,https\n",
			want:    "重复",
		},
		{
			name:    "全部停用",
			content: "name,host,port,scheme,enabled\napp,example.com,443,https,0\n",
			want:    "没有启用",
		},
		{
			name:    "host 带 scheme",
			content: "name,host,port,scheme\napp,https://example.com,443,https\n",
			want:    "不要带 scheme",
		},
		{
			name:    "expect 非法",
			content: "name,host,port,scheme,expect\napp,example.com,443,https,ok\n",
			want:    "expect",
		},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			path := writeTempFile(t, "targets.csv", c.content)
			_, _, err := loadTargets(path, true)
			if err == nil {
				t.Fatalf("应报错，实际通过")
			}
			if !strings.Contains(err.Error(), c.want) {
				t.Fatalf("错误信息应包含 %q，实际：%v", c.want, err)
			}
		})
	}
}

func TestNormalizeTargetTLS(t *testing.T) {
	tg := Target{Name: "vip", Host: "10.1.2.3", Port: 443, Scheme: "TLS", Path: "/x", Expect: "2xx", Enabled: true}
	if err := normalizeTarget(&tg); err != nil {
		t.Fatalf("normalize 失败：%v", err)
	}
	if tg.Scheme != "tls" || tg.Path != "" || tg.Expect != "" {
		t.Fatalf("tls 目标应清空 path/expect 并小写 scheme：%+v", tg)
	}
}

func TestIsNumericExpect(t *testing.T) {
	for _, s := range []string{"200", "401", "599"} {
		if !isNumericExpect(s) {
			t.Errorf("%s 应被识别为状态码", s)
		}
	}
	for _, s := range []string{"2xx", "99", "600", "2000", "", "abc"} {
		if isNumericExpect(s) {
			t.Errorf("%q 不应被识别为状态码", s)
		}
	}
}
