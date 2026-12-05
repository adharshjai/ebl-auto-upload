@echo off
setlocal
title PCL EBL iHub adapter
cd /d "%~dp0" || exit /b 1
set "IHUB_PY=%~dp0.venv\Scripts\python.exe"
if not exist "%IHUB_PY%" goto setup
if not exist "config.local.json" goto setup
if /i "%~1"=="check" goto check
if not "%~1"=="" goto usage
rem The broker password comes from IHUB_BROKER_PASSWORD. If it is not set, the adapter asks for it.
"%IHUB_PY%" -B -u -m ebl_ihub --config config.local.json
if errorlevel 1 pause
exit /b %ERRORLEVEL%
:check
"%IHUB_PY%" -B -m ebl_ihub --config config.local.json --check
exit /b %ERRORLEVEL%
:setup
echo Run Setup_iHub_Adapter.cmd first, then fill in config.local.json.
pause
exit /b 1
:usage
echo Usage: Start_iHub_Adapter.cmd [check]
exit /b 2
