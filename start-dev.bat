@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

set "ROOT=%~dp0"
set "PY=%ROOT%.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [ERROR] 未找到 .venv，请先运行 start.bat 完成依赖安装。
  pause
  exit /b 1
)

rem 迭代版：dev 分支工作区 + 独立数据副本，不写入正式版数据与 .env。
set "UTD_PORT=8900"
set "UTD_DATA_DIR=%ROOT%.worktrees\dev-data"
set "UTD_ENABLE_SCHEDULER=false"
set "UTD_ENABLE_WORKER=true"
set "UTD_OPEN_BROWSER=1"

echo.
echo   UTD24 Radar - 迭代预览版（dev）
echo   地址: http://127.0.0.1:8900
echo   数据: .worktrees\dev-data（正式版数据的本地副本，不影响 8899）
echo   关闭此窗口或按 Ctrl+C 即可停止。
echo.
"%PY%" -m app
if errorlevel 1 pause
endlocal
