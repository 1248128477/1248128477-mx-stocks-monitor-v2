@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] venv not found. Run install.bat first.
  exit /b 1
)

set "PORT=8080"
if not "%~1"=="" set "PORT=%~1"

echo ============================================================
echo  monitor local site - http://localhost:%PORT%
echo  (Press Ctrl+C to stop)
echo ============================================================
start "" "http://localhost:%PORT%/indexA.html"
".venv\Scripts\python.exe" -m http.server %PORT% --bind 127.0.0.1 --directory web
endlocal
