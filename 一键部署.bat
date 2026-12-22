@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 千川视频工作台 · 一键部署

echo ============================================
echo   千川视频工作台 · 一键部署
echo   依赖 + 语音模型 + ffmpeg 全自动准备
echo ============================================
echo.

echo [1/4] 检查 Python...
set "PY="
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PY if exist "C:\Program Files\Python312\python.exe" set "PY=C:\Program Files\Python312\python.exe"
if not defined PY if exist "C:\Program Files\Python313\python.exe" set "PY=C:\Program Files\Python313\python.exe"
if not defined PY (
  where python >nul 2>nul
  if not errorlevel 1 set "PY=python"
)
if not defined PY goto :nopython
"%PY%" -c "import sys" >nul 2>nul
if errorlevel 1 goto :nopython
echo       Python OK: %PY%

echo [2/4] 检查 Python 依赖...
"%PY%" -c "import faster_whisper, rapidocr, edge_tts, numpy, PIL, cv2, av, sherpa_onnx" >nul 2>nul
if not errorlevel 1 goto :deps_ok
echo       正在安装依赖（首次约几分钟，请耐心等待）...
"%PY%" -m pip install -r "%~dp0requirements.txt" -i https://mirrors.aliyun.com/pypi/simple/ --timeout 300 --retries 5
if not errorlevel 1 goto :deps_verify
echo       阿里云源失败，改试清华源...
"%PY%" -m pip install -r "%~dp0requirements.txt" -i https://pypi.tuna.tsinghua.edu.cn/simple/ --timeout 300 --retries 5
:deps_verify
"%PY%" -c "import faster_whisper, rapidocr, edge_tts, numpy, PIL, cv2, av, sherpa_onnx" >nul 2>nul
if errorlevel 1 goto :deps_fail
:deps_ok
echo       Python 依赖 OK

echo [3/4] 检查 SenseVoice 语音模型...
if exist "%~dp0models\sensevoice\model.int8.onnx" if exist "%~dp0models\sensevoice\tokens.txt" goto :model_ok
set "MS_URL=https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main"
where curl >nul 2>nul
if errorlevel 1 goto :nocurl
if not exist "%~dp0models\sensevoice" mkdir "%~dp0models\sensevoice"
if not exist "%~dp0models\sensevoice\model.int8.onnx" (
  echo       正在下载 model.int8.onnx（约 229MB）...
  curl -L --fail --retry 5 --retry-delay 3 -C - -o "%~dp0models\sensevoice\model.int8.onnx.part" "%MS_URL%/model.int8.onnx"
  if errorlevel 1 goto :model_fail
  move /y "%~dp0models\sensevoice\model.int8.onnx.part" "%~dp0models\sensevoice\model.int8.onnx" >nul
)
if not exist "%~dp0models\sensevoice\tokens.txt" (
  echo       正在下载 tokens.txt ...
  curl -L --fail --retry 5 --retry-delay 3 -o "%~dp0models\sensevoice\tokens.txt" "%MS_URL%/tokens.txt"
  if errorlevel 1 goto :model_fail
)
:model_ok
echo       SenseVoice 模型 OK

echo [4/4] 检查 ffmpeg...
if exist "%~dp0tools\ffmpeg-bin\ffmpeg.exe" if exist "%~dp0tools\ffmpeg-bin\ffprobe.exe" goto :ff_ok
if exist "D:\Tools\ffmpeg-bin\ffmpeg.exe" if exist "D:\Tools\ffmpeg-bin\ffprobe.exe" goto :ff_ok
where ffmpeg >nul 2>nul
if not errorlevel 1 goto :ff_ok
echo       未检测到 ffmpeg，自动下载官方构建（约百兆，请耐心等待）...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; $ErrorActionPreference='Stop'; $d=Join-Path $env:TEMP 'ffmpeg-win64.zip'; Invoke-WebRequest -Uri 'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip' -OutFile $d; $x=Join-Path $env:TEMP 'ffmpeg-win64'; if(Test-Path $x){Remove-Item $x -Recurse -Force}; Expand-Archive -LiteralPath $d -DestinationPath $x -Force; $bin=Get-ChildItem -Path $x -Recurse -Filter 'ffmpeg.exe' | Select-Object -First 1; $probe=Get-ChildItem -Path $x -Recurse -Filter 'ffprobe.exe' | Select-Object -First 1; $dst=Join-Path (Get-Location) 'tools\ffmpeg-bin'; New-Item -ItemType Directory -Path $dst -Force | Out-Null; Copy-Item $bin.FullName (Join-Path $dst 'ffmpeg.exe') -Force; Copy-Item $probe.FullName (Join-Path $dst 'ffprobe.exe') -Force"
if errorlevel 1 goto :ff_fail
:ff_ok
echo       ffmpeg OK

if not exist "%~dp0config.json" copy /y "%~dp0config.example.json" "%~dp0config.json" >nul

echo.
echo ============================================
echo   部署完成！
echo   下一步：双击「启动工作台.bat」
echo   可选：在 config.json 里填 ai_key 开启 AI 判定
echo ============================================
echo.
pause
exit /b 0

:nopython
echo.
echo  [错误] 没找到 Python 3.12/3.13。
echo  请先安装 Python（安装时勾选 Add python to PATH）后重跑本脚本。
echo  下载：https://www.python.org/downloads/
pause
exit /b 1

:deps_fail
echo.
echo  [失败] 依赖安装失败，请检查网络后重跑本脚本。
pause
exit /b 1

:nocurl
echo.
echo  [失败] 系统没有 curl，无法下载模型。
echo  请升级到 Windows 10 1803 以上，或手动下载模型到 models\sensevoice\。
pause
exit /b 1

:model_fail
echo.
echo  [失败] 模型下载中断。请删除 models\sensevoice\ 下的 .part 文件后重跑本脚本。
pause
exit /b 1

:ff_fail
echo.
echo  [失败] ffmpeg 自动下载失败。
echo  请手动下载 ffmpeg 并把 ffmpeg.exe / ffprobe.exe 放进 tools\ffmpeg-bin\。
pause
exit /b 1
