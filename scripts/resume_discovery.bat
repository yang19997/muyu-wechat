@echo off
setlocal EnableExtensions

rem Keep this launcher ASCII-only: cmd.exe may read UTF-8 Chinese text incorrectly.
set "PROJECT_ROOT=%~dp0.."
pushd "%PROJECT_ROOT%" >nul 2>&1
if errorlevel 1 goto :project_path_error

if not exist ".venv\Scripts\python.exe" goto :environment_missing

set /p "START_NAME=Original start account display name: "
set /p "END_NAME=Original end account display name: "

if "%START_NAME%"=="" goto :missing_range
if "%END_NAME%"=="" goto :missing_range

set "HANDOFF_OPTION="
if exist "config\hermes_handoff.json" set "HANDOFF_OPTION=--handoff"

".venv\Scripts\python.exe" -m src.wechat_monitor.cli scan-range --resume --start-display-name "%START_NAME%" --stop-after-display-name "%END_NAME%" %HANDOFF_OPTION%
set "EXIT_CODE=%ERRORLEVEL%"
popd
echo.
pause
exit /b %EXIT_CODE%

:project_path_error
echo Cannot open the project folder next to this script.
pause
exit /b 1

:environment_missing
echo Project environment is missing. Run setup_env.bat first.
popd
pause
exit /b 1

:missing_range
echo Start and end account names are both required. No scan was started.
popd
pause
exit /b 1
