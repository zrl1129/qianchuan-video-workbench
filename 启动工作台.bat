@echo off
chcp 936 >nul
cd /d "%~dp0"
title 千川视频工作台

set "PY="
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PY if exist "C:/Program Files/Python312/python.exe" set "PY=C:/Program Files\Python312\python.exe"
if not defined PY if exist "C:/Program Files/Python313/python.exe" set "PY=C:/Program Files\Python313\python.exe"
if defined PY goto :has_py
where python >nul 2>nul
if errorlevel 1 goto :nopython
python -c "import sys" >nul 2>nul
if errorlevel 1 goto :fakepython
set "PY=python"

:has_py
"%PY%" -c "import faster_whisper, rapidocr, edge_tts, numpy, PIL, cv2" >nul 2>nul
if errorlevel 1 (
  echo.
  echo  ============================================
  echo    千川视频工作台
  echo  ============================================
  echo.
  echo  检测到当前 Python 缺少运行依赖。
  echo  请先双击本目录的「一键部署.bat」（或「安装依赖.bat」）安装依赖，
  echo  或打开命令行执行：
  echo    "%PY%" -m pip install -r "%~dp0requirements.txt" -i https://mirrors.aliyun.com/pypi/simple/
  echo  依赖装好后再重新双击本文件启动。
  pause
  exit /b 1
)
echo.
echo  ============================================
echo    千川视频工作台 启动中...
echo  ============================================
echo.
echo   浏览器会自动打开 http://127.0.0.1:8756
echo   如果没自动打开，手动复制上面地址到浏览器
echo.
echo   关闭本窗口即可停止服务
echo.
"%PY%" server.py
if errorlevel 1 (
  echo.
  echo   [错误] 启动失败，请把上面的报错信息截图反馈
  pause
)
goto :eof

:nopython
echo.
echo  [错误] 还没安装 Python。
echo  请到 https://www.python.org/downloads/ 安装 Python 3.12 或 3.13，
echo  安装时勾选 Add python to PATH，装好后再双击本文件。
pause
exit /b 1

:fakepython
echo.
echo  [错误] 检测到的 python 不是真正可用的 Python！
echo  多半只是 Windows 应用商店的占位程序（一运行就跳去商店）。
echo  请到 https://www.python.org/downloads/ 安装 Python 3.12 或 3.13，
echo  安装时勾选 Add python to PATH，装好后重新双击本文件。
pause
exit /b 1
