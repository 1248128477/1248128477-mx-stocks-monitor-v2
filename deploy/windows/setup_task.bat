@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

net session >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Please run as Administrator ^(right click - Run as administrator^).
  pause
  exit /b 1
)

set "ROOT=%CD%"
set "TASK_SCAN=monitor_scan_2min"
set "TASK_PUSH=monitor_feishu_15min"
set "TASK_CLOSE=monitor_close"
set "SCAN_BAT=%ROOT%\deploy\windows\run_scan.bat"
set "PUSH_BAT=%ROOT%\deploy\windows\run_push.bat"
set "CLOSE_BAT=%ROOT%\deploy\windows\run_close.bat"

echo ============================================================
echo  Register Windows Task Scheduler for monitor
echo  Root: %ROOT%
echo ============================================================

echo [1/3] scan every 2 min, 09:00-15:05, weekdays ...
schtasks /Create /TN "%TASK_SCAN%" /TR "\"%SCAN_BAT%\"" /SC MINUTE /MO 2 /ST 09:00 /ET 15:05 /D MON,TUE,WED,THU,FRI /F

echo [2/3] 15-min feishu card, from 09:02 every 15 min, weekdays ...
schtasks /Create /TN "%TASK_PUSH%" /TR "\"%PUSH_BAT%\"" /SC MINUTE /MO 15 /ST 09:02 /ET 15:47 /D MON,TUE,WED,THU,FRI /F

echo [3/3] close-day fuse at 15:30 weekdays ...
schtasks /Create /TN "%TASK_CLOSE%" /TR "\"%CLOSE_BAT%\"" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 15:30 /F

echo.
echo [OK] tasks registered. Verify:
echo   schtasks /query /tn monitor_scan_2min /fo LIST
echo Remove all with remove_task.bat
pause
endlocal
