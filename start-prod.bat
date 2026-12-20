@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

set "ROOT=%~dp0"
set "PY=%ROOT%.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [ERROR] 未找到 .venv，请先在项目根目录运行 start.bat 完成依赖安装。
  pause
  exit /b 1
)
if not exist "%ROOT%.worktrees\prod\app\main.py" (
  echo [ERROR] 未找到正式版工作树 .worktrees\prod。
  echo         请在项目根目录执行: git worktree add .worktrees/prod main
  echo         并复制 .env 到 .worktrees\prod\.env 作为正式配置。
  pause
  exit /b 1
)

rem 正式版：main 分支的独立工作树 + 真实数据目录（由 .worktrees\prod\.env 决定）。
set "UTD_PORT=8899"
set "UTD_ENABLE_SCHEDULER=true"
set "UTD_ENABLE_WORKER=true"
set "UTD_OPEN_BROWSER=1"

echo.
echo   UTD24 Radar - 正式版（main）
echo   地址: http://127.0.0.1:8899
echo   代码: .worktrees\prod（main 分支，不受根目录 dev 改动影响）
echo   关闭此窗口或按 Ctrl+C 即可停止。
echo.
pushd "%ROOT%.worktrees\prod"
"%PY%" -m app
set "APP_EXIT=%ERRORLEVEL%"
popd
if not "%APP_EXIT%"=="0" pause
endlocal
