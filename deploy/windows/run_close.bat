@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] venv not found. Run install.bat first.
  exit /b 1
)

rem .env 由 config/settings.py 加载器读取。
set "LOCAL_MODE=1"
set "CLOSE_DAY=1"
set "OPENBLAS_NUM_THREADS=1"
set "OMP_NUM_THREADS=1"
set "MKL_NUM_THREADS=1"
set "NUMEXPR_NUM_THREADS=1"
set "PYTHONIOENCODING=utf-8"
set "TZ=Asia/Shanghai"

echo [close] %DATE% %TIME% start
".venv\Scripts\python.exe" scripts\run_scan.py >> logs\close.log 2>&1
set "RC=%ERRORLEVEL%"
echo [close] done rc=%RC% %DATE% %TIME%
endlocal & exit /b %RC%
