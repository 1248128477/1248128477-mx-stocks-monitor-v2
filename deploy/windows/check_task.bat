@echo off
chcp 65001 >nul
setlocal

echo ============================================================
echo  monitor scheduled tasks - current status
echo ============================================================
echo.
echo [1] scan task (every 2 min)
schtasks /query /tn "monitor_scan_2min" /fo LIST /v 2>nul | findstr /C:"TaskName" /C:"Status" /C:"Start Time" /C:"Next Run Time" /C:"Repeat: Every" /C:"Scheduled Task State"
if errorlevel 1 echo     NOT REGISTERED
echo.
echo [2] feishu 15-min task
schtasks /query /tn "monitor_feishu_15min" /fo LIST /v 2>nul | findstr /C:"TaskName" /C:"Status" /C:"Start Time" /C:"Next Run Time" /C:"Repeat: Every" /C:"Scheduled Task State"
if errorlevel 1 echo     NOT REGISTERED
echo.
echo [3] close-day fuse
schtasks /query /tn "monitor_close" /fo LIST /v 2>nul | findstr /C:"TaskName" /C:"Status" /C:"Start Time" /C:"Next Run Time" /C:"Scheduled Task State"
if errorlevel 1 echo     NOT REGISTERED
echo.
echo ============================================================
echo  If any shows NOT REGISTERED, run setup_task.bat as Administrator.
echo  To see full details: schtasks /query /tn monitor_scan_2min /fo LIST /v
echo ============================================================
pause
endlocal
