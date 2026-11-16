@echo off
rem 在 Windows（Go 1.20）上构建 Win7 单文件 exe：x64（netcheck.exe）与 32 位（netcheck-windows-386.exe）。
rem Win10/11 上同样可以构建，但必须安装 Go 1.20 并把 go.exe 放进 PATH。
setlocal
cd /d "%~dp0"

set /p VERSION=<VERSION
if "%VERSION%"=="" set VERSION=0.0.0-dev

set GOOS=windows
set CGO_ENABLED=0

if not exist dist mkdir dist

go version | findstr /C:"go1.20" >nul
if errorlevel 1 echo 警告：当前 go 不是 1.20，产物可能无法在 Win7 运行。

set GOARCH=amd64
go build -trimpath -ldflags "-s -w -X main.version=%VERSION%" -o dist\netcheck.exe .
if errorlevel 1 (
    echo 构建失败：netcheck.exe
    exit /b 1
)
certutil -hashfile dist\netcheck.exe SHA256
echo 完成：dist\netcheck.exe（v%VERSION%，Win7 x64）

rem 32 位 Win7 用 netcheck-windows-386.exe（PE32，与 x64 同一套源码）
set GOARCH=386
go build -trimpath -ldflags "-s -w -X main.version=%VERSION%" -o dist\netcheck-windows-386.exe .
if errorlevel 1 (
    echo 构建失败：netcheck-windows-386.exe
    exit /b 1
)
certutil -hashfile dist\netcheck-windows-386.exe SHA256
echo 完成：dist\netcheck-windows-386.exe（v%VERSION%，Win7 x86）
