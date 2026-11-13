package main

import (
	"bytes"
	"html/template"
	"time"
)

// 报告模板刻意只用 table/div 与内联样式，避免 flex/grid/CSS 变量，
// 以便在 Win7 自带的 IE11（甚至 IE9 模式）里正常显示。
const htmlTemplate = `<!DOCTYPE html>
<html>
<head>
<meta http-equiv="X-UA-Compatible" content="IE=edge">
<meta charset="utf-8">
<title>IIMS 联通性检测报告 {{ts .Meta.StartedAt}}</title>
<style>
body{font-family:"Microsoft YaHei",SimSun,Arial,sans-serif;font-size:13px;color:#222;margin:18px;background:#fff;}
h1{font-size:20px;margin:0 0 4px 0;}
h2{font-size:15px;margin:22px 0 8px 0;border-left:4px solid #2b6cb0;padding-left:8px;}
p.meta{margin:2px 0;color:#555;}
table{border-collapse:collapse;width:100%;}
th,td{border:1px solid #cfd6de;padding:5px 7px;text-align:left;vertical-align:top;}
th{background:#eef2f7;font-weight:bold;white-space:nowrap;}
tr.pass td.v{color:#1a7f37;font-weight:bold;}
tr.warn td.v{color:#b26a00;font-weight:bold;}
tr.fail td.v{color:#c62828;font-weight:bold;}
.summary td{width:25%;text-align:center;font-size:15px;}
.summary .num{font-size:22px;font-weight:bold;}
.pass{color:#1a7f37;}
.warn{color:#b26a00;}
.fail{color:#c62828;}
.muted{color:#777;}
.detail{border:1px solid #cfd6de;border-top:none;padding:8px 10px;background:#fafbfc;}
.detail ul{margin:4px 0 4px 18px;padding:0;}
.detail li{margin:2px 0;}
code{font-family:Consolas,"Courier New",monospace;font-size:12px;}
textarea{width:100%;height:180px;font-family:Consolas,"Courier New",monospace;font-size:12px;}
button{font-size:13px;padding:4px 14px;margin-right:8px;}
.note{margin-top:6px;color:#555;}
.box{border:1px solid #cfd6de;padding:10px;background:#fafbfc;}
</style>
</head>
<body>
<h1>IIMS 联通性检测报告</h1>
<p class="meta">工具版本 netcheck v{{.Meta.Version}}　检测时间 {{ts .Meta.StartedAt}}　总耗时 {{dur .Meta.Elapsed}}</p>
<p class="meta">本机 {{osText .Local}}　计算机名 {{.Meta.Machine}}　出口 IP {{.Meta.EgressIP}}</p>
<p class="meta">目标清单 {{.Source}}（{{.Total}} 条，启用 {{.Enabled}} 条）　超时 {{dur .Opt.Timeout}}　重试 {{.Opt.Retry}} 次</p>

<h2>结论汇总</h2>
<table class="summary">
<tr>
<td>总数<br><span class="num">{{.Total}}</span></td>
<td class="pass">通过 PASS<br><span class="num">{{.Sum.Pass}}</span></td>
<td class="warn">警告 WARN<br><span class="num">{{.Sum.Warn}}</span></td>
<td class="fail">失败 FAIL<br><span class="num">{{.Sum.Fail}}</span></td>
</tr>
</table>

<h2>目标明细</h2>
<table>
<tr><th>#</th><th>名称</th><th>分组</th><th>地址</th><th>结论</th><th>耗时</th><th>原因码</th></tr>
{{range $i, $r := .Results}}
<tr class="{{cls $r.Verdict}}">
<td>{{inc $i}}</td>
<td>{{$r.Target.Name}}</td>
<td>{{$r.Target.Group}}</td>
<td><code>{{$r.Target.Endpoint}}</code></td>
<td class="v">{{$r.Verdict}}</td>
<td>{{dur $r.Elapsed}}</td>
<td>{{codes $r}}</td>
</tr>
{{if or $r.Reasons $r.Notes}}
<tr><td colspan="7" class="detail">
{{range $r.Reasons}}<div class="{{cls .Level}}">● {{.Text}}</div>{{end}}
{{range $r.Notes}}<div class="muted">提示：{{.}}</div>{{end}}
{{if $r.Cert}}<div>证书：<code>{{cert $r.Cert}}</code></div>{{end}}
{{if $r.Hops}}<div class="muted">HTTP 跳转：{{range $r.Hops}}<code>{{.Status}}</code> {{.URL}} {{end}}</div>{{end}}
<table>
<tr><th>层级</th><th>结果</th><th>耗时</th><th>详情</th></tr>
{{if $r.DNS.Attempted}}<tr><td>DNS</td><td>{{state $r.DNS}}</td><td>{{dur $r.DNS.Elapsed}}</td><td>{{$r.DNS.Detail}}</td></tr>{{end}}
{{if $r.TCP.Attempted}}<tr><td>TCP</td><td>{{state $r.TCP}}</td><td>{{dur $r.TCP.Elapsed}}</td><td>{{$r.TCP.Detail}}</td></tr>{{end}}
{{if $r.TLS.Attempted}}<tr><td>TLS 握手</td><td>{{state $r.TLS}}</td><td>{{dur $r.TLS.Elapsed}}</td><td>{{$r.TLS.Detail}}</td></tr>{{end}}
{{if $r.TLS12.Attempted}}<tr><td>TLS 1.2</td><td>{{state $r.TLS12}}</td><td>{{dur $r.TLS12.Elapsed}}</td><td>{{$r.TLS12.Detail}}</td></tr>{{end}}
{{if $r.TLS10.Attempted}}<tr><td>TLS 1.0</td><td>{{state $r.TLS10}}</td><td>{{dur $r.TLS10.Elapsed}}</td><td>{{$r.TLS10.Detail}}</td></tr>{{end}}
{{if $r.HTTP.Attempted}}<tr><td>HTTP</td><td>{{state $r.HTTP}}</td><td>{{dur $r.HTTP.Elapsed}}</td><td>{{$r.HTTP.Detail}}</td></tr>{{end}}
</table>
</td></tr>
{{end}}
{{end}}
</table>

<h2>本机 TLS 1.2 支持</h2>
<div class="box">
<p>结论：<b class="{{cls .Local.Conclusion}}">{{.Local.Conclusion}}</b>（只读检测，未修改任何系统设置）</p>
<ul>
{{range .Local.Notes}}<li>{{.}}</li>{{end}}
{{if .Local.ProbeDetail}}<li>系统栈实测：{{.Local.ProbeDetail}}</li>{{end}}
{{range .Local.Reasons}}<li class="{{cls .Level}}">{{.Text}}</li>{{end}}
</ul>
</div>

{{if .Sugs}}
<h2>处置建议</h2>
<div class="box"><ul>
{{range .Sugs}}<li><code>{{.Code}}</code> {{.Text}}</li>{{end}}
</ul></div>
{{end}}

<h2>一键复制</h2>
<p>
<button type="button" onclick="copyAll();return false;">复制全部结果</button>
<button type="button" onclick="selectAll();return false;">全选</button>
<span id="copymsg" class="note"></span>
</p>
<textarea id="raw" readonly>{{.CopyText}}</textarea>
<p class="note">说明：本报告为离线自包含 HTML，不引用任何外部脚本或样式；复制失败时点「全选」再按 Ctrl+C。</p>

<script type="text/javascript">
function selectAll(){
  var t = document.getElementById('raw');
  t.focus(); t.select();
}
function copyAll(){
  selectAll();
  var ok = false;
  try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
  document.getElementById('copymsg').innerHTML = ok ? '已复制到剪贴板，可直接粘贴。' : '浏览器不允许自动复制，已全选，请按 Ctrl+C。';
  return false;
}
</script>
</body>
</html>
`

type htmlData struct {
	Meta     ReportMeta
	Source   string
	Total    int
	Enabled  int
	Opt      Options
	Results  []Result
	Local    *LocalTLS
	Sugs     []Suggestion
	Sum      Summary
	CopyText string
}

func buildHTML(meta ReportMeta, source string, total, enabled int, opt Options, results []Result, local *LocalTLS, sugs []Suggestion, copyText string) ([]byte, error) {
	if local == nil {
		local = &LocalTLS{Conclusion: "无法判定"}
	}
	funcs := template.FuncMap{
		"dur":    durationText,
		"inc":    func(i int) int { return i + 1 },
		"cert":   certText,
		"codes":  func(r Result) string { return r.reasonCodes() },
		"ts":     func(t time.Time) string { return t.Format("2006-01-02 15:04:05") },
		"osText": func(l *LocalTLS) string { return l.osText() },
		"cls": func(v string) string {
			switch v {
			case VerdictPass, "已启用":
				return "pass"
			case VerdictWarn, "未启用":
				return "warn"
			case VerdictFail, "无法判定":
				return "fail"
			}
			return "muted"
		},
		"state": func(l Layer) string {
			if !l.Attempted {
				return "-"
			}
			if l.OK {
				return "通过"
			}
			return "失败"
		},
	}
	tpl, err := template.New("report").Funcs(funcs).Parse(htmlTemplate)
	if err != nil {
		return nil, err
	}
	var buf bytes.Buffer
	buf.WriteString("\ufeff") // UTF-8 BOM：IE 在文件双击打开时更稳地识别编码
	err = tpl.Execute(&buf, htmlData{
		Meta:     meta,
		Source:   source,
		Total:    total,
		Enabled:  enabled,
		Opt:      opt,
		Results:  results,
		Local:    local,
		Sugs:     sugs,
		Sum:      summarize(results),
		CopyText: copyText,
	})
	if err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}
