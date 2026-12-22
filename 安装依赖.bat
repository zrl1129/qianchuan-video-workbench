@echo off
chcp 936 >nul
cd /d "%~dp0"
echo.
echo  ============================================
echo    千川视频工作台 · 安装依赖
echo  ============================================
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
"%PY%" -m pip --version >nul 2>nul
if errorlevel 1 (
  echo.
  echo  [错误] 当前 Python 没有可用的 pip。
  echo  请重新安装 Python 3.12 或 3.13，安装时勾选 Add python to PATH 和 pip。
  pause
  exit /b 1
)
echo  正在用阿里云镜像安装依赖（首次约几分钟，请耐心等待）...
"%PY%" -m pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/ --timeout 300 --retries 5
if errorlevel 1 (
  echo  阿里云源失败，改试清华源...
  "%PY%" -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple --timeout 300 --retries 5
)
if errorlevel 1 (
  echo  清华源失败，改试官方源...
  "%PY%" -m pip install -r requirements.txt -i https://pypi.org/simple/ --timeout 300 --retries 5
)
if errorlevel 1 (
  echo.
  echo  [失败] 依赖安装失败，请检查网络后重试。
  pause
  exit /b 1
)
"%PY%" -c "import faster_whisper, rapidocr, edge_tts, numpy, PIL, cv2; print('依赖安装完成')"
if errorlevel 1 (
  echo.
  echo  [失败] 依赖装了但导入失败，请把上面的报错截图反馈。
  pause
  exit /b 1
)
echo.
echo  ============================================
echo    安装完成！现在可以双击 启动工作台.bat
echo  ============================================
pause
