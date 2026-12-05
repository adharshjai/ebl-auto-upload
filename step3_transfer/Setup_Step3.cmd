@echo off
setlocal
cd /d "%~dp0" || exit /b 1
echo Step 3 setup: makes a private Python environment in this folder.
echo It does not contact the JEOL PC and does not send any files.
echo.
set "S3_PY=py -3"
%S3_PY% -c "import sys; assert sys.version_info>=(3,10)" >nul 2>&1
if not errorlevel 1 goto python_ready
set "S3_PY=python"
%S3_PY% -c "import sys; assert sys.version_info>=(3,10)" >nul 2>&1
if errorlevel 1 goto no_python
:python_ready
if exist ".venv\Scripts\python.exe" goto have_venv
%S3_PY% -m venv .venv
if errorlevel 1 goto failed
:have_venv
if not exist "config.local.json" copy "config.example.json" "config.local.json" >nul
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto no_packages
".venv\Scripts\python.exe" -c "import paramiko; print('Dependencies OK')"
if errorlevel 1 goto failed
echo.
echo Setup complete. Next: fill in config.local.json, then run  Run_Step3.cmd probe
pause
exit /b 0
:no_packages
echo.
echo Could not download the SFTP package (no internet on this PC?).
echo FTP mode still works. For SFTP, install paramiko from a wheel folder:
echo   .venv\Scripts\python.exe -m pip install --no-index --find-links WHEEL_FOLDER paramiko
pause
exit /b 1
:no_python
echo Python 3.10 or newer was not found. Install Python (64-bit) first.
pause
exit /b 1
:failed
echo Setup failed. Read the error above.
pause
exit /b 1
