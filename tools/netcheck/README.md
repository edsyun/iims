# netcheck — 联通性检测工具（Win7 x64 / x86 / macOS）

面向 **Windows 7 SP1 x64** 与 **macOS** 的**单文件命令行工具**：一键检测 POS 相关域名 / IP 的
DNS、TCP、TLS 与 HTTP 连通性，顺带体检本机 TLS 1.2 能力，产出自包含 HTML 报告、CSV、JSON
与可一键复制的纯文本结论。

- 单文件、无安装、无依赖、不需管理员、不写系统目录、不上传数据：
  Windows 用 `netcheck.exe`（x64）或 `netcheck-windows-386.exe`（32 位系统），
  macOS 用 `netcheck-macos`（通用二进制，Intel / Apple Silicon 都能跑）。
- 只读：**绝不修改注册表、系统设置或目标服务**；注册表只读、HTTP 只发一次 GET。
- 面向现场：先连 VPN，再双击 / 执行，30 秒内拿到可贴进工单 / 群聊的结论。

## 1. 为什么是 Go 1.20

Go 1.20 是最后一个官方支持 Windows 7 的工具链（Go 1.21 起最低要求 Win10）。
用 `CGO_ENABLED=0` 交叉编译出的 exe 是纯静态 PE，PE 子系统版本 6.1，Win7 可直接运行。
选择 Go 而不是 PowerShell 的原因：Win7 自带 PowerShell 2.0 / .NET 3.5 不支持 TLS 1.2 与
`Invoke-WebRequest`，用它做检测反而会得出错误结论。
同一份源码用 Go 1.20 交叉编译 darwin/arm64 与 darwin/amd64，macOS 侧零依赖（不依赖 Homebrew）。

> 注意：Go 的 TLS 栈**不经过系统栈**（Windows=Schannel，macOS=SecureTransport），
> 因此「Go 能连上」不等于「浏览器能打开」。工具把这两件事分开报告：连接性结论用 Go 判定，
> 浏览器能力另做本机 TLS 1.2 体检，并可选用 `--system-tls-probe` 借 curl 的系统栈后端实测。

## 2. 检测模型（五层）

| 层 | 做什么 | 失败时 |
| --- | --- | --- |
| DNS | 域名解析（IP 直连自动跳过） | `DNS_FAIL`，不再继续 |
| TCP | 向 host:port 发起连接，区分超时 / RST / 其他 | `TCP_TIMEOUT` / `TCP_REFUSED` / `TCP_ERROR` |
| TLS | 握手、协商版本与套件、读证书、链校验、TLS 1.2 / 1.0 单独探测 | `TLS_HANDSHAKE`；证书问题记 **WARN** |
| HTTP | 手动跟随最多 5 次跳转，记录每一跳状态码 | 按 `expect` 口径判定 |
| 人工 | 可选 `--open-browser` 用 IE / Safari 打开 4 个应用后台页面 | 仅作人工确认，不影响结论 |

证书检查覆盖：链是否受信、SAN 是否匹配、是否过期、剩余天数是否低于阈值（默认 7 天）。
Win7 上 Go 1.20 的证书链校验走 CryptoAPI，macOS 上走系统 Keychain 根证书库——
**企业自建根证书只要装在系统里就能被识别**。

### 结果分级

- `PASS`：链路通且符合预期。
- `WARN`：链路通，但有需要关注的事实（证书链/名称/临期、HTTP 401/403、非预期 3xx、
  TLS 1.2 不支持）。**证书问题默认不算失败**——链路通不通与证书对不对是两件事。
  需要严格时加 `--cert-strict`，证书异常升级为 `FAIL`。
- `FAIL`：DNS / TCP / TLS 握手失败，或 HTTP 状态码明确不符合预期（5xx、非预期 4xx 等）。

### 401 / 403 可配置

按 `expect` 取值决定 401/403 如何计：

| expect | 401 / 403 | 说明 |
| --- | --- | --- |
| `any`（链路通） | PASS | 只要拿到 HTTP 响应就算通，适用于文件服务器 80 端口 |
| `2xx`（默认，https 应用页） | WARN | 需要登录/被网关拦截，链路本身是通的 |
| `strict` | FAIL | 要求"干净的可访问页面"时使用 |
| 具体状态码（如 `401`） | 精确匹配 | 等于该码 PASS，否则 FAIL |

## 3. 内置目标（10 条）

| 名称 | 分组 | 地址 | 口径 |
| --- | --- | --- | --- |
| posstore-offline | 应用 | https://posstore-offline.cdf-hn.com/adm/ | 2xx |
| possvc-offline | 应用 | https://possvc-offline.cdf-hn.com/adm/ | 2xx |
| posstore | 应用 | https://posstore.cdf-hn.com/pos/adm/ | 2xx |
| possvc | 应用 | https://possvc.cdf-hn.com/pos/adm/ | 2xx |
| update-cos | 文件 | pos-update-txyprod-cos.cdf-hn.com:443 | 仅 TLS（telnet） |
| pos-file | 文件 | pos-file.cdf-hn.com:443 | 仅 TLS（telnet） |
| pos-file1 | 文件 | https://pos-file1.cdf-hn.com/123.txt | 2xx（文件可下载） |
| pos-file2 / 3 / 4 | 文件 | pos-file2/3/4.cdf-hn.com:443 | 仅 TLS（telnet） |

原始清单共 15 个地址（10 个 telnet 443 + 5 个浏览器地址）：4 个应用域名的 telnet 与 `/adm/`
页面是同一批主机，合并为 4 条应用目标；pos-file1 的 telnet 与 `/123.txt` 合并为 1 条 https 目标；
其余 5 个纯 telnet 地址（update-cos、pos-file、pos-file2/3/4）按「仅 TLS」检测——去重后 10 条，
而不是 15 条。

## 4. 用法

Windows：双击 `netcheck.exe` 即用内置清单跑一次，结束后停在快捷键提示，窗口不会闪退。

macOS 首次使用（从浏览器 / 聊天工具下载的二进制会被 Gatekeeper 隔离）：

```bash
chmod +x netcheck-macos
xattr -d com.apple.quarantine netcheck-macos   # 提示“无法验证开发者”时执行
./netcheck-macos                                # 或直接双击（在终端里运行效果最好）
```

```text
netcheck-macos                       内置 10 条目标完整检测
netcheck-macos --local-tls           只体检本机 TLS 1.2
netcheck-macos --targets my.csv      自定义清单（全量替换内置）
netcheck-macos --open-browser        额外用 Safari 打开 4 个应用后台页面
netcheck-macos --system-tls-probe    用 curl 的系统栈后端实测 TLS 1.2
netcheck-macos --verbose             每层明细都打印到控制台
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--targets FILE` | `targets.csv` | 存在即**全量替换**内置清单；显式指定但缺失会报错 |
| `--timeout` | `5s` | 单次连接/握手超时 |
| `--retry` | `1` | 失败重试次数 |
| `--concurrency` | `4` | 并发检测数（不要超过 16） |
| `--cert-min-days` | `7` | 证书剩余天数告警阈值 |
| `--cert-strict` | 关 | 证书异常按 FAIL 计 |
| `--out DIR` | 二进制同级 | 报告输出目录 |
| `--no-copy` | 关 | 结束后不自动复制结果 |
| `--open-browser` | 关 | 用 IE（Windows）/ Safari（macOS）打开 4 个 `/adm/` 页面 |
| `--open-ie` | 关 | 同 `--open-browser`，兼容 Win7 旧参数 |
| `--system-tls-probe` | 关 | 借本机 curl 的系统栈后端实测 TLS 1.2（Windows=Schannel / macOS=SecureTransport） |
| `--schannel-probe` | 关 | 同 `--system-tls-probe`，兼容 Win7 旧参数 |
| `--system-tls-url` | 第一个 https 目标 | 系统栈实测使用的 URL（旧名 `--schannel-url` 仍可用） |
| `--local-tls` | 关 | 只做本机 TLS 1.2 体检 |
| `--verbose` | 关 | 控制台打印每层明细 |
| `--no-interactive` | 关 | 不进入 C/O/I/Q 交互（CI / 远程执行用） |
| `--version` | — | 显示版本与目标平台 |

退出码：`0` 全部通过或仅有警告；`1` 存在 FAIL；`2` 参数或清单错误。

### 快捷键（检测结束后）

- `C` 复制完整结果到剪贴板
- `O` 打开 HTML 报告
- `I` 打开报告所在文件夹
- `Q` 退出

macOS / Linux 的终端是行缓冲：输入字母后需按**回车**确认；Windows 单击即生效。

## 5. targets.csv

`targets.csv` 放在 exe 同级目录即可自动生效（也可 `--targets` 指定）。样例见
[`targets.sample.csv`](targets.sample.csv)，**建议用记事本 / VS Code 以 UTF-8（带 BOM）保存**，
Excel 直接另存为「CSV UTF-8」也不会破坏中文分组名。

| 列 | 必填 | 说明 |
| --- | --- | --- |
| `name` | 是 | 唯一名称，重复会报错 |
| `host` | 是 | 只填域名或 IP，不要带 `https://` 与路径 |
| `port` | 是 | 1–65535 |
| `scheme` | 是 | `https` / `http` / `tls`（`tls` = 只做 TCP + TLS，即 telnet 443） |
| `group` | 否 | 分组，默认「未分组」 |
| `path` | 否 | 默认 `/`；`tls` 目标忽略 |
| `expect` | 否 | `any` / `2xx` / `3xx` / `strict` / 100–599；https 默认 `2xx`，http 默认 `any` |
| `sni` | 否 | 覆盖 TLS SNI（域名默认用 host） |
| `host_header` | 否 | 覆盖 HTTP Host 头（回源到指定站点时用） |
| `enabled` | 否 | `1/true/yes` 启用（默认），`0/false/no` 停用 |

CSV 是**全量替换**语义：文件里有几行就检测几行，不与内置清单合并，行为最容易预期。

## 6. 输出

默认写到二进制同级目录，文件名为 `netcheck-YYYYMMDD-HHMMSS.*`：

| 文件 | 用途 |
| --- | --- |
| `.html` | 自包含报告（IE11 / Safari 均可打开，含一键复制按钮，无任何外部资源） |
| `.csv` | UTF-8 BOM + CRLF，Win7 Excel 双击打开中文不乱码 |
| `.json` | 机器可读，便于后续归档 / 对比 |
| `.txt` | 纯文本结论（CRLF），可直接贴工单 |

检测结束自动把 `.txt` 同款内容写入剪贴板：Windows 走 `CF_UNICODETEXT`（失败时用 PowerShell 2.0 兜底），
macOS 走 `pbcopy`（强制 UTF-8 locale，避免无 LANG 环境下中文被写成空内容）。
中文与换行在记事本、飞书、网页表单里都能正常粘贴。

## 7. 本机 TLS 1.2 检测

Windows 结论分三档：**已启用 / 未启用 / 无法判定**。证据全部只读取：

| 证据 | 位置 | 含义 |
| --- | --- | --- |
| IE 勾选项 | `HKCU\...\Internet Settings\SecureProtocols` 的 `0x800` 位 | IE11「使用 TLS 1.2」是否勾选 |
| WinHTTP 默认协议 | `HKLM\...\Internet Settings\WinHttp\DefaultSecureProtocols` 的 `0x800` 位 | KB3140245 引入，影响 .NET / WinHTTP 程序 |
| Schannel 开关 | `HKLM\SYSTEM\...\SCHANNEL\Protocols\TLS 1.2\Client` 的 `Enabled` / `DisabledByDefault` | 系统 TLS 栈是否禁用 TLS 1.2 |
| 系统栈实测 | `--system-tls-probe` 时借 curl 的 Schannel 后端 | 直接验证系统栈能不能协商 TLS 1.2 |

判定优先级：Schannel 显式禁用 → 未启用；任一处有 TLS 1.2 启用证据 → 已启用；
实测通过以实测为准；注册表完全读不到 → 无法判定（不猜）。
`0x800` 的位定义来自微软 KB3140245（TLS 1.0=`0x80`、TLS 1.1=`0x200`、TLS 1.2=`0x800`）。

未启用时给出可操作处置：IE「Internet 选项 → 高级」勾选 TLS 1.2，并确认已安装 KB3140245
（WinHTTP）与 KB4474419（SHA-2 签名支持）。**工具只报告，不代改注册表**。

macOS 结论为 **不适用**：系统没有 IE / Schannel 那样的 TLS 注册表开关，TLS 1.2/1.3 由系统网络栈
（SecureTransport / Network.framework）提供，现行 macOS 默认启用。浏览器能否打开目标，直接看各目标的
TLS 层结果；要实测系统栈就加 `--system-tls-probe`（借 `/usr/bin/curl` 的 SecureTransport 后端，
只发一次只读 GET），实测通过 / 失败会覆盖「不适用」结论并写进报告。

## 8. 构建

```bash
# 需要 Go 1.20（最后一个支持 Win7 的官方版本；macOS 产物也用它交叉编译）
GO=/path/to/go1.20/bin/go ./build.sh            # 全部：Windows + macOS（默认）
GO=/path/to/go1.20/bin/go ./build.sh windows    # 只出 dist/netcheck.exe
GO=/path/to/go1.20/bin/go ./build.sh darwin     # 只出 macOS 产物
# Windows 上构建 exe：build.bat
```

产物：

| 文件 | 平台 |
| --- | --- |
| `dist/netcheck.exe` | Windows 7 SP1 x64 |
| `dist/netcheck-windows-386.exe` | Windows 7 SP1 x86（32 位） |
| `dist/netcheck-darwin-arm64` | macOS Apple Silicon |
| `dist/netcheck-darwin-amd64` | macOS Intel |
| `dist/netcheck-macos` | 通用二进制（lipo 合并 + ad-hoc 签名） |

构建参数：`CGO_ENABLED=0`、`-trimpath`、`-ldflags "-s -w -X main.version=$(cat VERSION)"`。
**不使用 UPX**（压缩壳常被杀软误报）。

校验产物：

```bash
objdump -p dist/netcheck.exe | grep -i subsystem   # 应为 6.1 / Windows CUI
file dist/netcheck-windows-386.exe                 # PE32 executable (console) Intel 80386
file dist/netcheck-macos                           # Mach-O universal binary (x86_64 arm64)
./dist/netcheck-macos --version
```

单元测试（全部离线，不连真实目标）：

```bash
go test ./...
```

## 9. 真机验收清单

### Win7 x64

1. 未连 VPN 运行一次：应用与文件域名应 `FAIL`（DNS 失败），说明检测生效而非假通过。
2. 连上 VPN 再运行：应用与文件服务器应 `PASS` 或带证书 `WARN`；仅 TLS 目标
   （update-cos / pos-file / pos-file2-4）应 TLS 握手成功，`pos-file1` 的 `/123.txt` 应返回 2xx。
3. 控制台中文、颜色正常，无乱码（UTF-16 直写控制台，不依赖代码页）。
4. 结束后按 `C`，粘贴到记事本：中文、换行、结论完整。
5. 双击 HTML 报告：IE11 能打开、表格正常、点「复制全部结果」能复制。
6. Excel 双击 CSV：中文表头不乱码，列不串位。
7. `--local-tls`：与现场实际 IE 勾选状态一致；勾选 TLS 1.2 后复测应变为「已启用」。
8. 断网 / 关闭目标端口各测一次，确认失败原因码可区分（DNS / 超时 / RST / 握手）。

### macOS

1. `chmod +x netcheck-macos` 后直接执行，能打印帮助与版本（`--version` 显示 darwin-arm64 或 darwin-amd64）。
2. 未连 VPN 跑一次：应用域名 `FAIL`（DNS）；连上 VPN 后 `PASS` / 证书 `WARN`。
3. 终端里颜色正常，重定向到文件时无 ANSI 转义；中文列对齐。
4. 结束后自动复制，`pbpaste` / 粘贴到飞书：中文完整（无 LANG 环境也不会变空）。
5. `open` 打开 HTML 报告，Safari 能正常显示并点「全选 / 复制」。
6. `--local-tls` 显示「不适用」并说明原因；加 `--system-tls-probe` 后应显示
   「SecureTransport 成功协商 TLS 1.2」。
7. 交互输入 `C` 后回车能复制、`Q` 后回车能退出。

## 10. 已知限制

- 支持范围：Windows 7 SP1（x64 用 `netcheck.exe`，**32 位用 `netcheck-windows-386.exe`**）与
  macOS（Intel / Apple Silicon）。WinXP、Linux 不在支持范围（Linux 源码可编译，但本机 TLS 体检
  与系统栈实测不适用）。
- 32 位 exe 请只用于 32 位系统：在 64 位 Windows 上运行时，本机 TLS 体检读注册表拿到的是
  WOW64 重定向视图（`HKLM\SOFTWARE` 之下），三档结论可能失真；连接性检测（DNS/TCP/TLS/HTTP）
  不受影响。64 位系统请用 x64 版。
- Go 的 TLS 栈与系统栈不同：连接性结论代表"网络与目标服务是否可达"，
  浏览器能否打开还要看本机 TLS 1.2 与加密套件（用 `--local-tls` / `--system-tls-probe` 交叉验证）。
- 证书问题默认记 `WARN`，不会把"链路通但证书不受信"误判为断链；需要严格口径用 `--cert-strict`。
- 不检测代理设置：若 IE / 系统配了代理而直连不通，结果会反映直连事实。
- 报告目录默认在二进制同级；放到 `Program Files` 等只读位置时会退回当前目录并在控制台提示。
- CSV 仅支持 UTF-8（带不带 BOM 均可）；用 Excel 另存为 ANSI/GBK 时中文分组名可能乱码，不影响检测。
- macOS 产物未做 Apple 公证（notarization）：从网络下载后首次运行需 `xattr -d com.apple.quarantine`，
  或在「系统设置 → 隐私与安全性」里点「仍要打开」。内网分发不触发隔离属性时可直接运行。
- macOS 没有 IE，`--open-browser` 用 Safari；`--local-tls` 的三档注册表结论不适用（显示「不适用」）。

## 11. 目录结构

```text
tools/netcheck/
  main.go            参数解析、并发执行、报告落盘、交互
  check.go           单目标四层编排与证书原因映射
  check_dns.go       DNS
  check_tcp.go       TCP（超时 / RST / 其他）
  check_tls.go       TLS 握手、证书、TLS1.2/1.0 探测
  check_http.go      HTTP 跳转链与 401/403 口径
  local.go           本机 TLS 1.2 结论解释（纯函数，可测）
  local_windows.go   注册表只读取证（Windows）
  local_darwin.go    系统版本采集 + macOS「不适用」口径
  local_other.go     其它平台占位（无法判定）
  console_windows.go UTF-16 控制台、颜色、剪贴板、单键读取、ShellExecute
  console_other.go   ANSI 颜色、pbcopy、open / Safari、行缓冲输入
  printer.go         控制台表格与中文对齐
  report_text.go     一键复制文本 / txt
  report_html.go     自包含 IE11 / Safari 报告
  report_csv.go      Excel 友好 CSV
  report_json.go     JSON
  system_tls_probe.go 可选 curl 系统栈实测（Schannel / SecureTransport）
  targets.go         内置清单 + CSV 读取与校验
  targets.sample.csv 样例清单
```

Windows 本机构建用 `build.bat`；跨平台构建用 `build.sh`（`windows` / `darwin` / 默认全部）。
