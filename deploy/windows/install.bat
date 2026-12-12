@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."
echo ============================================================
echo  monitor - Windows local install
echo ============================================================

where py >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Python launcher "py" not found. Install Python 3.12 from python.org first.
  exit /b 1
)

rem 用 3.12 建 venv（与 GitHub Actions 一致，依赖兼容性最稳）。
echo [1/4] create venv (.venv) with Python 3.12 ...
py -3.12 -m venv .venv
if errorlevel 1 (
  echo [WARN] Python 3.12 not available, fallback to default py ...
  py -m venv .venv
)
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] venv creation failed.
  exit /b 1
)

echo [2/4] upgrade pip ...
".venv\Scripts\python.exe" -m pip install -q --upgrade pip

echo [3/4] install dependencies (akshare/pandas/eltdx, pinned) ...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo [ERROR] dependency install failed.
  exit /b 1
)

echo [4/4] prepare dirs and .env ...
if not exist logs mkdir logs
if not exist cache mkdir cache
if not exist data mkdir data
if not exist web mkdir web
if not exist .env copy /Y .env.example .env >nul

echo.
echo [OK] install finished.
echo Next:
echo   1) edit .env: fill FEISHU_WEBHOOK / FEISHU_SECRET
echo   2) double-click test_scan.bat to verify
echo   3) run setup_task.bat as Administrator to register the 2-min scheduler
pause
endlocal
