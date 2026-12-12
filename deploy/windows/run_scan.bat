@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] venv not found. Run install.bat first.
  exit /b 1
)

rem 单实例锁：上一轮扫描未结束时本轮直接退出，防止写 CSV 冲突。
set "LOCK=%~dp0..\..\cache\scan.lock"
if exist "%LOCK%" (
  echo [SKIP] previous scan still running ^(lock exists^): %LOCK%
  exit /b 0
)
if not exist "cache" mkdir cache
type nul > "%LOCK%"

rem .env 由 config/settings.py 的加载器读取（LOCAL_MODE/ELTDX/FEISHU_* 等），
rem 不在 bat 里解析，避免中文注释的编码问题。
rem 稳定性：BLAS 单线程，避免 numpy 多线程与业务线程池叠加触发段错误。
set "OPENBLAS_NUM_THREADS=1"
set "OMP_NUM_THREADS=1"
set "MKL_NUM_THREADS=1"
set "NUMEXPR_NUM_THREADS=1"
set "PYTHONIOENCODING=utf-8"
set "TZ=Asia/Shanghai"
rem 本地模式：写本地 CSV/归档/页面 + 推飞书，但不 git push、不推 Pages。
set "LOCAL_MODE=1"

echo [scan] %DATE% %TIME% start
".venv\Scripts\python.exe" scripts\run_scan.py >> logs\scan.log 2>&1
set "RC=%ERRORLEVEL%"
echo [scan] done rc=%RC% %DATE% %TIME%

del "%LOCK%" >nul 2>&1
endlocal & exit /b %RC%
