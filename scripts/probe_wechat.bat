@echo off
setlocal
cd /d "%~dp0.."

if not exist ".venv\Scripts\python.exe" (
  echo Project environment is missing. Run setup first.
  pause
  exit /b 1
)

".venv\Scripts\python.exe" -m src.wechat_monitor.cli probe
echo.
pause
