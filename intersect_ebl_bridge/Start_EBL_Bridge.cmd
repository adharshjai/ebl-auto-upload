@echo off
setlocal
title EBL INTERSECT Bridge
cd /d "%~dp0" || exit /b 1
set "BRIDGE_PY=%~dp0.venv\Scripts\python.exe"

if exist "%BRIDGE_PY%" goto config
echo First run: setting up Python environment...
py -3 -m venv .venv || goto nopython
"%BRIDGE_PY%" -m pip install -r requirements.txt || goto failed

:config
if exist config.json goto password
copy config.example.json config.json >nul
echo Created config.json. Set "inbox" to the folder EBL jobs arrive in, save, then run this again.
notepad config.json
exit /b 1

:password
if /i "%~1"=="scan" goto scan
if defined EBL_BRIDGE_BROKER_PASSWORD goto run
echo Broker password missing. Run this once, then open a new window:
echo     setx EBL_BRIDGE_BROKER_PASSWORD "your-broker-password"
goto failed

:run
"%BRIDGE_PY%" -B -m ebl_bridge --config config.json
if errorlevel 1 goto failed
exit /b 0

:scan
"%BRIDGE_PY%" -B -m ebl_bridge --config config.json --scan-once
exit /b %ERRORLEVEL%

:nopython
echo Python 3.10 or newer is needed. Install it from python.org (tick "Add to PATH").
:failed
pause
exit /b 1
