@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] venv not found. Run install.bat first.
  exit /b 1
)

set "PYTHONIOENCODING=utf-8"
set "TZ=Asia/Shanghai"

echo ============================================================
echo  Probe eltdx (domestic network recommended)
echo  PASS -^> safe to enable ELTDX_ENABLED=1 in .env
echo  FAIL -^> keep 0, original per-stock source will be used
echo ============================================================
".venv\Scripts\python.exe" scripts\probe_eltdx.py
echo.
pause
endlocal
