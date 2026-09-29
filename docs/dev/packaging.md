# 打包与图标（Nuitka）

> 本文是 [`AGENTS.md`](../../AGENTS.md) 的子文档。README 的「打包」一节只留一行指针。
> 版本号如何"烤"进产物见 AGENTS.md §2 第 7 条（`scripts/stamp_build.py` / `iims/_buildinfo.py`）。

## 1. 三平台构建

用 Nuitka 生成桌面应用（macOS / Windows / Linux），**会自动带上 `assets/` 里的应用图标**：

```bash
scripts/build_app.sh                              # macOS → dist/智能巡检管理系统.app
BUILD_TARGET=both scripts/build_app_linux.sh      # Linux → dist/iims + dist/iims-gui
scripts\build_app_windows.bat                     # Windows → dist\智能巡检管理系统.exe（图形界面）
```

Windows 与 Linux 都支持 `BUILD_TARGET` 选择构建目标（如命令行版放进计划任务）：

| 脚本 | `BUILD_TARGET` | 产物 |
| --- | --- | --- |
| `build_app_windows.bat` | `gui`（默认） | `dist\智能巡检管理系统.exe`（无控制台窗口） |
| | `cli` | `dist\iims.exe`（保留控制台，可放进计划任务） |
| | `both` | 两者都产出 |
| `build_app_linux.sh` | `cli`（默认）/ `gui` / `both` | `dist/iims` / `dist/iims-gui` |

```bat
:: Windows 上同时产出图形界面与命令行版
set BUILD_TARGET=both
scripts\build_app_windows.bat
```

其余可调项：`BUILD_MODE=standalone`（目录模式，启动更快、体积更大）、`PYTHON=<解释器路径>`。

**解释器的默认值各脚本不同**：`build_app_linux.sh` 与 `build_app_windows.bat` 用 `.venv/bin/python`
与 `python`，而 `build_app.sh` 默认 `.venv311/bin/python`——本机只维护了 `.venv311`（3.11）这一个环境，
PySide6 也装在里面，所以它同时承担桌面端构建。若按 `docs/dev/testing.md` 的「两个 venv」用 3.14 的
桌面端 `.venv`，传 `PYTHON=.venv/bin/python scripts/build_app.sh` 即可；缺 `PYTHON=` 覆盖又删掉
`.venv311` 时，报错是 `.venv311/bin/python: No such file or directory` 紧跟
`FULL_VERSION: unbound variable`（后者只是前者连带的结果，不是版本脚本本身的问题）。

macOS 脚本还带 `--update-check=never`：Nuitka 的更新检查要写 `~/Library/Caches/Nuitka`，那目录在
本机被系统保护（`chown`/`chmod` 都报 `Operation not permitted`），写缓存抛 `PermissionError`
会让构建在编译前就崩掉。别把它当成可删的冗余选项。

## 2. 应用图标（`assets/`）

`assets/` 下已随仓库提供三平台图标，无需自己准备：

| 文件 | 用途 |
| --- | --- |
| `app.icns` | macOS（含 16~1024 全部尺寸） |
| `app.ico` | Windows（含 16/24/32/48/64/128/256） |
| `app.png` | Linux（512×512） |
| `app-icon-1024.png` | 母版 |

图标含义：**连续曲率圆角方 + 蓝色对角渐变底 + 白色雷达波纹 + 白色对勾**——
波纹代表持续探测、对勾代表探测通过。网格与圆角按 Apple HIG 的 macOS 图标规范
（1024 画布、图形 824 居中、圆角半径 185.4、投影 28 模糊 / Y 偏移 12 / 黑色 50%），
配色沿用界面的设计令牌（primary `#3B82F6`）。

需要改图标时，编辑 `assets/make_icon.py` 里的绘制逻辑后重新生成：

```bash
.venv/bin/python assets/make_icon.py         # 覆盖生成上面四个文件
```

- **几何常量集中在文件顶部**，改它们不需要动任何坐标：`CANVAS`、`CONTENT`
  （留白自动推导）、`CORNER_RADIUS`、`SHADOW_BLUR`、`SHADOW_OFFSET_Y`、`SHADOW_ALPHA`；
- **圆角是 Apple「连续曲率」方形**（每角三段三次贝塞尔），不是圆弧也不是普通圆角矩形
  ——这正是 HIG 与「随手画圆角」的差异所在；
- **主图形按相对比例绘制**：同心圆环与对勾都以图形边长 `u` 为单位定位，缩放不走形；
- 只用 **PySide6**（已有依赖）+ macOS 自带 `iconutil` 绘制与打包，不需要 Xcode；
- Windows 的 `.ico` 需要 `Pillow`（可选，仅在生成图标时需要）：
  `.venv/bin/pip install Pillow`；
- 打包脚本对图标是**可选**的——图标缺失时构建照常进行，只是不带图标。

## 3. 界面图标（内联 SVG）

窗口/任务栏图标与界面里的按钮、页签图标由 [`iims/ui/icons.py`](../../iims/ui/icons.py)
统一提供，不再从 `assets/` 按路径读取——三个 Nuitka 构建脚本都没有
`--include-data-files`，打包后 `assets/` 并不存在，所以界面图标以**内联 SVG** 形式
随代码发布：

```python
from iims.ui import icons

btn.setIcon(icons.button_icon(btn, "play"))   # 颜色随按钮 variant 自动取白/红/常规色
tab.addTab(page, icons.icon("database"), "数据库巡检")
```

- 图标是 **24×24 线性风格**（1.8 线宽、圆头圆角），配色只取 `theme.COLORS`；
- 每个图标同时登记 `Normal` 与 `Disabled` 两态，控件禁用时 Qt 自动取灰色那份；
- 应用启动时由 `iims/main.py` 调 `icons.apply_app_icon(app)` 设置窗口图标。
