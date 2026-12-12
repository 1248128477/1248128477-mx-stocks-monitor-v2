@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] venv not found. Run install.bat first.
  exit /b 1
)

rem 手动测试一轮：DRY_RUN=1 只写本地 CSV/页面，不推飞书、不 git push。
rem 用法：test_scan.bat                 -> 用当前时间（须在刻点内）
rem       test_scan.bat "2026-12-12 15:00" -> 指定历史时刻
rem .env 由 config/settings.py 加载器读取（FEISHU/ELTDX 等）。

set "DRY_RUN=1"
set "LOCAL_MODE=1"
set "FORCE=1"
if "%~1"=="" (set "SCAN_NOW=") else (set "SCAN_NOW=%~1")

set "OPENBLAS_NUM_THREADS=1"
set "OMP_NUM_THREADS=1"
set "MKL_NUM_THREADS=1"
set "NUMEXPR_NUM_THREADS=1"
set "PYTHONIOENCODING=utf-8"
set "TZ=Asia/Shanghai"

echo [test] DRY_RUN scan, SCAN_NOW=%SCAN_NOW%
".venv\Scripts\python.exe" scripts\run_scan.py
echo.
echo [test] exit code = %ERRORLEVEL%
echo [test] pages regenerated in .\web  -- open start_web.bat to preview
pause
endlocal
