@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] venv not found. Run install.bat first.
  exit /b 1
)

rem 从 .env 读取 FEISHU_WEBHOOK / FEISHU_SECRET（由 config/settings.py 加载器处理），
rem 发一张测试卡片到飞书，收到即表示通道正常。
set "PYTHONIOENCODING=utf-8"
set "TZ=Asia/Shanghai"

echo ============================================================
echo  Feishu channel test - send one test card
echo  Credentials are read from .env (FEISHU_WEBHOOK / FEISHU_SECRET)
echo ============================================================
".venv\Scripts\python.exe" scripts\test_feishu.py
echo.
pause
endlocal
