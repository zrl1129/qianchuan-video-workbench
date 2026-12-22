@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 千川实时盯盘

echo ============================================
echo   千川实时盯盘
echo ============================================
echo.

set "NODE=%~dp0qc_monitor\node.exe"
set "CHROME=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" set "CHROME=C:\Program Files\Google\Chrome\Application\chrome.exe"
set "PROFILE=%~dp0qc_monitor\chrome-profile"

echo [1/3] 检查运行环境...
if not exist "%NODE%" (
  echo   错误：缺少内置运行环境 qc_monitor\node.exe
  echo   请不要移动或删除 qc_monitor 文件夹。
  pause
  exit /b 1
)
if not exist "%CHROME%" (
  echo   错误：没找到谷歌浏览器，请先安装 Chrome。
  pause
  exit /b 1
)

echo [2/3] 启动专用浏览器（调试模式）并打开千川...
if not exist "%PROFILE%" mkdir "%PROFILE%" >nul 2>&1
start "" "%CHROME%" --remote-debugging-port=9222 --user-data-dir="%PROFILE%" --no-first-run --no-default-browser-check "https://qianchuan.jinritemai.com/"

echo [3/3] 启动盯盘服务...
start "千川盯盘服务" cmd /k ""%NODE%" "%~dp0qc_monitor\monitor.js""
timeout /t 4 >nul
start "" "http://127.0.0.1:8791"

echo.
echo 完成！看板已打开：http://127.0.0.1:8791
echo.
echo 首次使用：在弹出的专用浏览器里扫码登录千川一次，
echo           以后双击本文件就不用再登录了。
echo 然后打开要盯的页面：直播大屏 / 计划列表 / 罗盘。
echo 停止盯盘：关闭那个「千川盯盘服务」黑窗口。
echo.
pause
