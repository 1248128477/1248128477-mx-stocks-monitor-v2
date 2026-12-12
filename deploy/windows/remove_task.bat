@echo off
chcp 65001 >nul
setlocal

net session >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Please run as Administrator.
  pause
  exit /b 1
)

echo Removing monitor scheduled tasks ...
schtasks /Delete /TN "monitor_scan_2min" /F
schtasks /Delete /TN "monitor_feishu_15min" /F
schtasks /Delete /TN "monitor_close" /F
echo [OK] done.
pause
endlocal
