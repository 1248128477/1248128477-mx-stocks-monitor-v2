@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] venv not found. Run install.bat first.
  exit /b 1
)

echo ============================================================
echo  monitor local site - http://localhost:8081
echo  (Press Ctrl+C to stop)
echo ============================================================
start "" "http://localhost:8081/indexA.html"
".venv\Scripts\python.exe" -m http.server 8081 --bind 127.0.0.1 --directory web
endlocal
