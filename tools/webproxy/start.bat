@echo off
chcp 65001 >nul
setlocal

REM WebProxy - a browser the AI searches with.
REM Runs from this folder. Keeps its profile in %USERPROFILE%\.webproxy.

cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
  echo [错误] 未找到 Python。请安装 Python 3.9+ 并勾选 "Add to PATH"。
  pause
  exit /b 1
)

if not exist ".installed" (
  echo [1/2] 安装依赖...
  python -m pip install -r requirements.txt -q
  if errorlevel 1 (
    echo [错误] 依赖安装失败。
    pause
    exit /b 1
  )
  echo [2/2] 安装 Chromium...
  python -m playwright install chromium
  if errorlevel 1 (
    echo [错误] Chromium 安装失败。若在国内网络，可先设置代理。
    pause
    exit /b 1
  )
  echo ok> .installed
)

echo 启动 WebProxy...
python server.py --port 8765
pause
