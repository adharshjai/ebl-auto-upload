@echo off
setlocal
title PCL Web Bridge
cd /d "%~dp0PCL_Web_Bridge_ARC" || exit /b 1
set "PCL_PY=%~dp0ARC_SSH_Bridge\.venv\Scripts\python.exe"
if not exist "%PCL_PY%" goto setup
if "%~1"=="" goto web
if /i "%~1"=="mark-ready" goto mark
if /i "%~1"=="status" goto control
if /i "%~1"=="choose-folder" goto control
goto usage
:web
"%PCL_PY%" -B -u run_web_bridge.py --open --watch
if errorlevel 1 goto failed
exit /b 0
:control
if not "%~2"=="" goto usage
"%PCL_PY%" -B -m Auto_Transfer.auto_transfer %1 --config "Auto_Transfer\config.json"
exit /b %ERRORLEVEL%
:mark
if "%~2"=="" goto usage
if not "%~3"=="" goto usage
"%PCL_PY%" -B -m Auto_Transfer.auto_transfer mark-ready "%~f2"
exit /b %ERRORLEVEL%
:setup
echo Python environment missing. Run Setup\1_Setup_Bridge.cmd first.
:failed
pause
exit /b 1
:usage
echo Usage: Start_Web_Bridge.cmd [status ^| choose-folder ^| mark-ready "full job folder"]
exit /b 2
