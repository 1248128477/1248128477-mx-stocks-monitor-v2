@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] venv not found. Run install.bat first.
  exit /b 1
)

rem .env 由 config/settings.py 加载器读取（FEISHU_* 等）。
set "LOCAL_MODE=1"
set "PYTHONIOENCODING=utf-8"
set "TZ=Asia/Shanghai"

echo [push] %DATE% %TIME% start
".venv\Scripts\python.exe" scripts\send_feishu.py >> logs\push.log 2>&1
set "RC=%ERRORLEVEL%"
echo [push] done rc=%RC% %DATE% %TIME%
endlocal & exit /b %RC%
