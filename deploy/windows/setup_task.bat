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

rem NOTE: /SC MINUTE cannot be combined with /D (weekday) - schtasks rejects it.
rem We limit the daily active window with /ST + /ET (09:00-15:05 / 09:02-15:47),
rem and the script's own tick/session guards handle exact trading minutes and
rem weekends (non-trading runs exit in ^<1s, harmless).
echo [1/3] scan: every 2 min, 09:00-15:05 ...
schtasks /Create /TN "%TASK_SCAN%" /TR "\"%SCAN_BAT%\"" /SC MINUTE /MO 2 /ST 09:00 /ET 15:05 /F

echo [2/3] feishu 15-min card: every 15 min, 09:02-15:47 ...
schtasks /Create /TN "%TASK_PUSH%" /TR "\"%PUSH_BAT%\"" /SC MINUTE /MO 15 /ST 09:02 /ET 15:47 /F

echo [3/3] close-day fuse: 15:30 weekdays ...
schtasks /Create /TN "%TASK_CLOSE%" /TR "\"%CLOSE_BAT%\"" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 15:30 /F

echo.
echo [OK] tasks registered. Verify with:
echo   schtasks /query /tn monitor_scan_2min /fo LIST /v
echo Remove all with remove_task.bat
pause
endlocal
