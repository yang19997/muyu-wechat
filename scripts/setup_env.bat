@echo off
setlocal
cd /d "%~dp0.."

py -3.11 -m venv .venv
if errorlevel 1 goto :failed

".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto :failed

echo Setup completed.
pause
exit /b 0

:failed
echo Setup failed. Keep this window open and report the error.
pause
exit /b 1
