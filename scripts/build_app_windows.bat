@echo off
rem ============================================================
rem 构建 Windows 可执行程序（Nuitka）
rem
rem 用法：在项目根目录双击本文件，或在 cmd 中执行：
rem     scripts\build_app_windows.bat
rem     set BUILD_TARGET=both & scripts\build_app_windows.bat
rem
rem 前置条件：
rem   1) 已安装 Python 3.11+ 并配好虚拟环境
rem   2) 已安装依赖：pip install -e .[desktop,build]
rem      （PySide6 在 desktop extra 里；只装 .[build] 会让 GUI 目标缺少 Qt）
rem   3) 有可用的 C 编译器；未安装时 Nuitka 会自动下载 MinGW64
rem      （脚本已带 --assume-yes-for-downloads）
rem
rem 可选环境变量：
rem   PYTHON        指定 Python 解释器，如 PYTHON=.venv\Scripts\python.exe
rem   BUILD_TARGET  构建目标：gui（默认，图形界面）/ cli（命令行）/ both
rem   BUILD_MODE    打包模式：onefile（默认，单文件 exe）/ standalone（目录）
rem
rem 产物（构建完成后位于 dist\）：
rem   cli  ：dist\iims.exe                （命令行巡检，保留控制台，可放进计划任务）
rem   gui  ：dist\智能巡检管理系统.exe     （图形界面，无控制台窗口）
rem   both ：两者都产出
rem   注意：Windows 默认构建 gui（双击即用），与 Linux 脚本默认 cli 不同。
rem
rem 参数差异（与 scripts/build_app_linux.sh 保持一致）：
rem   - 只有 gui 目标启用 Nuitka 的 pyside6 插件；cli 不 import Qt，
rem     不带该插件可避免白扛一个 Qt（体积差十几倍）。
rem   - --include-package=pymysql/redis/cryptography 两个目标都带：
rem     pymysql/redis 是数据库驱动（在 db_checkers 内延迟导入），
rem     cryptography 用于配置包口令加密（含 _rust.abi3.so 扩展模块），
rem     Nuitka 静态分析都可能看不到，需显式携带。
rem   - 图标两个目标都带（Windows 的 exe 图标在资源管理器/任务栏可见）。
rem
rem 注意：本文件必须保持 UTF-8 编码（脚本内切换 UTF-8 代码页以正确显示中文）。
rem ============================================================
setlocal
chcp 65001 >nul

pushd "%~dp0.."

if "%PYTHON%"=="" set "PYTHON=python"
set "APP_NAME=智能巡检管理系统"
set "CLI_NAME=iims"
set "COMPANY_NAME=IIMS"

rem ---- 版本号：唯一来源是 iims\__init__.py（规则 x.x.x.buildid）----
rem stamp_build.py 同时做两件事：① 把构建号写进 iims\_buildinfo.py（烤进产物）；
rem ② 导出变量文件供这里 call（不在批处理里做字符串/取模运算）。
rem Windows 的 FILEVERSION 是 4x16bit，每段必须 <=65535，超限时脚本按取模处理。
set "BUILD_VARS=%TEMP%\iims_build_vars.bat"
"%PYTHON%" scripts\stamp_build.py --bat-vars "%BUILD_VARS%"
if errorlevel 1 (
  echo 错误：生成构建信息失败（scripts\stamp_build.py）
  popd
  exit /b 1
)
call "%BUILD_VARS%"
echo 版本：%FULL_VERSION%（Windows 文件版本 %FILE_VERSION%）
set "GUI_ENTRY=iims\main.py"
set "CLI_ENTRY=iims\cli.py"
set "GUI_DESC=智能巡检管理系统 - 快速检测 VPN 下的 HTTPS 应用可用性"
set "CLI_DESC=智能巡检管理系统 - 命令行巡检（无图形环境）"

set "TARGET=%BUILD_TARGET%"
if "%TARGET%"=="" set "TARGET=gui"
if /i not "%TARGET%"=="gui" if /i not "%TARGET%"=="cli" if /i not "%TARGET%"=="both" (
  echo 错误：BUILD_TARGET 只能是 gui / cli / both，当前为 "%TARGET%"
  popd
  exit /b 1
)

set "MODE=%BUILD_MODE%"
if "%MODE%"=="" set "MODE=onefile"

set "ICON_ARG="
if exist "assets\app.ico" set "ICON_ARG=--windows-icon-from-ico=assets\app.ico"

if exist dist rmdir /s /q dist
if exist build rmdir /s /q build

echo 使用 %PYTHON% 打包（目标：%TARGET%，模式：%MODE%）...

set "RC=0"
if /i "%TARGET%"=="cli"  call :build_one "%CLI_NAME%" "%CLI_ENTRY%" force   "%CLI_DESC%" cli || set "RC=1"
if /i "%TARGET%"=="gui"  call :build_one "%APP_NAME%" "%GUI_ENTRY%" disable "%GUI_DESC%" gui || set "RC=1"
if /i "%TARGET%"=="both" (
  call :build_one "%CLI_NAME%" "%CLI_ENTRY%" force   "%CLI_DESC%" cli || set "RC=1"
  call :build_one "%APP_NAME%" "%GUI_ENTRY%" disable "%GUI_DESC%" gui || set "RC=1"
)

if not "%RC%"=="0" (
  echo 构建失败，请查看上方 Nuitka 输出。
  popd
  exit /b 1
)

echo 已生成:
if /i "%TARGET%"=="cli"  echo   dist\%CLI_NAME%.exe
if /i "%TARGET%"=="gui"  echo   dist\%APP_NAME%.exe
if /i "%TARGET%"=="both" (
  echo   dist\%CLI_NAME%.exe
  echo   dist\%APP_NAME%.exe
)
popd
endlocal
exit /b 0

rem ------------------------------------------------------------
rem 构建单个目标
rem   %1 产物名（不含 .exe）  %2 入口文件  %3 控制台模式
rem   %4 文件描述             %5 目标类型（gui / cli）
rem ------------------------------------------------------------
:build_one
set "EXTRA_ARGS=%ICON_ARG%"
if /i "%~5"=="gui" set "EXTRA_ARGS=--enable-plugin=pyside6 %ICON_ARG%"
echo [构建] %~1.exe
"%PYTHON%" -m nuitka ^
  --mode=%MODE% ^
  --windows-console-mode=%~3 ^
  --windows-company-name="%COMPANY_NAME%" ^
  --windows-product-name="%APP_NAME%" ^
  --windows-file-description="%~4" ^
  --windows-file-version=%FILE_VERSION% ^
  --windows-product-version=%FILE_VERSION% ^
  %EXTRA_ARGS% ^
  --output-dir=dist ^
  --output-filename="%~1.exe" ^
  --include-package=pymysql ^
  --include-package=redis ^
  --include-package=cryptography ^
  --assume-yes-for-downloads ^
  --remove-output ^
  %~2
if errorlevel 1 exit /b 1
exit /b 0
