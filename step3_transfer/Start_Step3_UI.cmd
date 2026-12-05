@echo off
setlocal
title EBL Step 3
set "S3_PY=%~dp0.venv\Scripts\python.exe"
if not exist "%S3_PY%" goto setup
"%S3_PY%" -B "%~dp0step3_ui.py" %*
if errorlevel 1 pause
exit /b %ERRORLEVEL%
:setup
echo Python environment missing. Run Setup_Step3.cmd first.
pause
exit /b 1
