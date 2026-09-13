@echo off
rem ============================================================
rem 构建 Windows 可执行程序（Nuitka）
rem
rem 用法：在项目根目录双击本文件，或在 cmd 中执行：
rem     scripts\build_app_windows.bat
rem
rem 前置条件：
rem   1) 已安装 Python 3.11+ 并配好虚拟环境
rem   2) 已安装依赖：pip install -e .[build]
rem   3) 有可用的 C 编译器；未安装时 Nuitka 会自动下载 MinGW64
rem      （脚本已带 --assume-yes-for-downloads）
rem
rem 可选环境变量：
rem   PYTHON      指定 Python 解释器，如 PYTHON=.venv\Scripts\python.exe
rem   BUILD_MODE  打包模式：onefile（默认，单文件 exe）/ standalone（目录）
rem
rem 注意：本文件必须保持 UTF-8 编码（脚本内切换 UTF-8 代码页以正确显示中文）。
rem 说明：--include-package=pymysql/redis 是因为数据库驱动在 db_checkers 内延迟
rem       导入，Nuitka 静态分析可能看不到，需显式携带。
rem ============================================================
setlocal
chcp 65001 >nul

pushd "%~dp0.."

if "%PYTHON%"=="" set "PYTHON=python"
set "APP_NAME=智能巡检管理系统"
set "APP_VERSION=0.1.0"
set "COMPANY_NAME=IIMS"
set "MODE=%BUILD_MODE%"
if "%MODE%"=="" set "MODE=onefile"

set "ICON_ARG="
if exist "assets\app.ico" set "ICON_ARG=--windows-icon-from-ico=assets\app.ico"

if exist dist rmdir /s /q dist
if exist build rmdir /s /q build

echo [1/2] 使用 %PYTHON% 打包（模式：%MODE%）...
"%PYTHON%" -m nuitka ^
  --mode=%MODE% ^
  --enable-plugin=pyside6 ^
  --windows-console-mode=disable ^
  --windows-company-name="%COMPANY_NAME%" ^
  --windows-product-name="%APP_NAME%" ^
  --windows-file-description="智能巡检管理系统 - 快速检测 VPN 下的 HTTPS 应用可用性" ^
  --windows-file-version=%APP_VERSION% ^
  --windows-product-version=%APP_VERSION% ^
  %ICON_ARG% ^
  --output-dir=dist ^
  --output-filename="%APP_NAME%.exe" ^
  --include-package=pymysql ^
  --include-package=redis ^
  --assume-yes-for-downloads ^
  --remove-output ^
  iims\main.py

if errorlevel 1 (
  echo [2/2] 构建失败，请查看上方 Nuitka 输出。
  popd
  exit /b 1
)

echo [2/2] 已生成: dist\%APP_NAME%.exe
popd
endlocal
